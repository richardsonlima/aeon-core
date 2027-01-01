"""The gate: evaluates axioms before an action runs and applies the verdict.

The decision path (``Gate.decide``) is synchronous, uses only the stdlib, and never
waits on I/O. Audit records and metrics are handed to the observation path through a
non-blocking queue.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import inspect
import logging
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast, overload

from aeon._util import digest, new_id, utc_now_iso
from aeon.axioms import _origin, _scope
from aeon.axioms._types import (
    Action,
    ActionBlocked,
    ActionLimited,
    Decision,
    Finding,
    Level,
    Mode,
    SafeStateActive,
    Violation,
    name_set,
)

if TYPE_CHECKING:
    from aeon.baseline import Monitor

logger = logging.getLogger(__name__)

AxiomFn = Callable[[Action], Any]
Approver = Callable[[Decision], bool]
F = TypeVar("F", bound=Callable[..., Any])


class AuditSink(Protocol):
    """What the gate needs from an audit log. ``emit`` must not block."""

    def emit(self, kind: str, data: Mapping[str, Any]) -> None:
        """Queue an audit event of type ``kind``."""


@dataclass(frozen=True)
class AxiomSpec:
    """A registered axiom: the rule function plus its declared level and scope."""

    name: str
    fn: AxiomFn
    level: Level
    tools: frozenset[str] | None = None
    description: str = ""
    origin: str | None = field(default=None, compare=False, repr=False)
    """Where the rule was loaded from. Loading it again from there replaces it."""

    def applies_to(self, tool: str) -> bool:
        return self.tools is None or tool in self.tools

    def check(self, action: Action) -> Finding | None:
        """Run the rule. Returns a finding when it objects, ``None`` when it passes."""
        result = self.fn(action)
        if result is True or result is None:
            return None
        if result is False:
            return Finding(self.name, self.level, self.description or f"{self.name} returned False")
        if isinstance(result, Violation):
            return Finding(self.name, result.level or self.level, result.reason)
        if isinstance(result, str):
            return Finding(self.name, self.level, result)
        raise TypeError(
            f"axiom {self.name!r} returned {type(result).__name__}; "
            "expected bool, None, str or Violation"
        )


def _captured(fn: Any) -> list[Any]:
    """The values a function carries besides its code: closure, default arguments, object."""
    cells = [c.cell_contents for c in getattr(fn, "__closure__", None) or ()]
    named = getattr(fn, "__kwdefaults__", None) or {}
    held = [*cells, *(getattr(fn, "__defaults__", None) or ()), *named.values()]
    return [*held, getattr(fn, "__self__", None)]


def _equal(a: Any, b: Any, built_in: bool) -> bool:
    if a is b:
        return True
    if not built_in:
        hash(a)  # a list two rules hold can be equal now and differ later: raises TypeError
    elif callable(a) and hasattr(a, "__self__") and hasattr(b, "__self__"):
        # a method of a value, such as ``schemas.get``, compares by the identity of the value
        return a.__name__ == b.__name__ and bool(a.__self__ == b.__self__)
    return type(a) is type(b) and bool(a == b)


def _same_rule(old: AxiomSpec, new: AxiomSpec) -> bool:
    """Whether ``new`` is ``old`` once more, so that it takes its place.

    True for the same object, the same rule loaded again from its file, the same code made
    again with the same values, and a function of a module defined again from other source
    (a notebook cell that was edited). In doubt they are two rules, and both apply.
    """
    if old is new or (old.origin is not None and old.origin == new.origin):
        return True
    one, two = old.fn, new.fn
    before, after = getattr(one, "__code__", None), getattr(two, "__code__", None)
    if before is None or after is None:
        return one is two and (old.level, old.tools) == (new.level, new.tools)
    where = (one.__module__, getattr(one, "__qualname__", ""))
    if where != (two.__module__, getattr(two, "__qualname__", "")):
        return False
    if before.co_filename != after.co_filename:
        return "<" not in where[1]  # not a lambda, nor made inside another function
    if before != after or (old.level, old.tools) != (new.level, new.tools):
        return False
    built_in = where[0] == "aeon.axioms.builtin"
    try:
        pairs = zip(_captured(one), _captured(two), strict=True)
        return all(_equal(a, b, built_in) for a, b in pairs)
    except Exception:  # an empty cell, or values that cannot be compared
        return False


def _has_default_name(spec: AxiomSpec) -> bool:
    """Whether the rule is a built-in one that was given no name of its own."""
    fn = spec.fn
    kind = str(getattr(fn, "__qualname__", "")).partition(".")[0]
    return getattr(fn, "__module__", None) == "aeon.axioms.builtin" and spec.name == kind


class AxiomRegistry:
    """An ordered, thread-safe collection of axioms, each with its own name."""

    def __init__(self, axioms: Iterable[AxiomSpec] = ()) -> None:
        self._lock = threading.Lock()
        self._axioms: dict[str, AxiomSpec] = {}
        for spec in axioms:
            self._keep(spec)

    def add(self, spec: AxiomSpec) -> None:
        """Add a rule. One with a name you chose takes the place of the rule with that name.

        A built-in rule made without ``name=`` is called after its kind, so two of them are
        two rules: both apply, and the later one gets a number (``deny_tools_2``).
        """
        if _has_default_name(spec):
            self._keep(spec)
            return
        with self._lock:
            old = self._axioms.get(spec.name)
            self._axioms[spec.name] = spec
        if old is not None and not _same_rule(old, spec):
            logger.warning("the rule %r was replaced by another with its name", spec.name)

    def _keep(self, spec: AxiomSpec) -> AxiomSpec:
        """Add a rule next to any other with its name, and return it as stored."""
        with self._lock:
            name, number = spec.name, 1
            while name in self._axioms and not _same_rule(self._axioms[name], spec):
                number += 1
                name = f"{spec.name}_{number}"
            if name != spec.name:
                logger.info("two rules are named %r; the later one is %r", spec.name, name)
                spec = dataclasses.replace(spec, name=name)
            self._axioms[name] = spec
            return spec

    def replace(self, spec: AxiomSpec) -> None:
        """Put ``spec`` in the place of the rule with its name, or add it when there is none."""
        with self._lock:
            self._axioms[spec.name] = spec

    def remove(self, name: str) -> None:
        with self._lock:
            self._axioms.pop(name, None)

    def clear(self) -> None:
        with self._lock:
            self._axioms.clear()

    def snapshot(self) -> tuple[AxiomSpec, ...]:
        with self._lock:
            return tuple(self._axioms.values())

    def __len__(self) -> int:
        return len(self._axioms)

    def __iter__(self) -> Any:
        return iter(self.snapshot())


@dataclass
class SafeState:
    """Why and since when an agent is held in Safe State."""

    agent: str
    reason: str
    decision_id: str
    since: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, str]:
        return {
            "agent": self.agent,
            "reason": self.reason,
            "decision_id": self.decision_id,
            "since": self.since,
        }


class KillSwitch:
    """Operator stop. While engaged, every action of every agent is blocked, in any mode."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._since: str | None = None

    @property
    def engaged(self) -> bool:
        return self._reason is not None

    @property
    def reason(self) -> str | None:
        return self._reason

    def engage(self, reason: str = "kill-switch engaged") -> None:
        with self._lock:
            self._reason = reason or "kill-switch engaged"
            self._since = utc_now_iso()

    def release(self) -> None:
        with self._lock:
            self._reason = None
            self._since = None

    def to_dict(self) -> dict[str, Any]:
        return {"engaged": self.engaged, "reason": self._reason, "since": self._since}


_GATE_KINDS = frozenset({"decision", "result", "mode", "kill_switch", "safe_state"})


class Gate:
    """Evaluates axioms for each action and applies the verdict according to the mode.

    Fail-safe rule: if an axiom or the gate itself raises, the verdict is BLOCK. In
    enforce mode the action does not run; in shadow mode it runs and the error is logged.
    """

    def __init__(
        self,
        axioms: AxiomRegistry | Iterable[AxiomSpec] | None = None,
        *,
        mode: Mode | str = Mode.SHADOW,
        audit: AuditSink | None = None,
        monitor: Monitor | None = None,
        approver: Approver | None = None,
        include_args: bool = False,
        include_principal: bool = False,
    ) -> None:
        if isinstance(axioms, AxiomRegistry):
            self.axioms = axioms
        else:
            self.axioms = AxiomRegistry(axioms or ())
        self.mode = Mode.parse(mode)
        self.audit = audit
        self.monitor = monitor
        self.approver = approver
        self.include_args = include_args
        self.include_principal = include_principal
        self.kill_switch = KillSwitch()
        self._lock = threading.Lock()
        self._safe: dict[str, SafeState] = {}
        self._subscribers: list[Callable[[Decision], None]] = []
        self._pending_safe = threading.local()
        self.counters: dict[str, int] = {
            "decisions": 0,
            "allowed": 0,
            "denied": 0,
            "gate_errors": 0,
            "subscriber_errors": 0,
        }

    # -- configuration -----------------------------------------------------------------

    def set_mode(self, mode: Mode | str) -> None:
        old = self.mode
        self.mode = Mode.parse(mode)
        self._emit("mode", {"from": old.value, "to": self.mode.value})

    def engage_kill_switch(self, reason: str = "kill-switch engaged") -> None:
        self.kill_switch.engage(reason)
        self._emit("kill_switch", {"engaged": True, "reason": reason})

    def release_kill_switch(self) -> None:
        self.kill_switch.release()
        self._emit("kill_switch", {"engaged": False})

    def subscribe(self, callback: Callable[[Decision], None]) -> Callable[[], None]:
        """Call ``callback`` after every decision. Returns an unsubscribe function."""
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    # -- safe state --------------------------------------------------------------------

    def safe_state(self, agent: str = "default") -> SafeState | None:
        return self._safe.get(agent)

    def safe_states(self) -> dict[str, SafeState]:
        with self._lock:
            return dict(self._safe)

    def reset(self, agent: str = "default") -> bool:
        """Release ``agent`` from Safe State. Returns whether it was held."""
        with self._lock:
            held = self._safe.pop(agent, None)
        if held is not None:
            self._emit("safe_state", {"agent": agent, "entered": False})
            if self.monitor is not None:
                self.monitor.reset_accumulated(agent)
        return held is not None

    # -- decision path -----------------------------------------------------------------

    def decide(self, action: Action) -> Decision:
        """Decide whether ``action`` may run. Never raises.

        An action without an ``origin`` gets one from the action running in the current
        context, so the decision records where it comes from (``Decision.action`` is the
        action with its origin).
        """
        t0 = time.perf_counter_ns()
        mode = self.mode
        try:
            action = _origin.resolve(action)
            frames = _scope.active_frames()
            mode = _scope.effective_mode(mode, frames)
            decision = self._decide(action, mode, t0)
            if frames:
                scopes = [frame.scope.to_dict() for frame in frames]
                decision = dataclasses.replace(decision, scope_sha256=digest(scopes))
        except Exception as exc:  # the gate itself failed: fail closed when enforcing
            decision = self._failed_decision(action, mode, t0, exc)
        entered: SafeState | None = getattr(self._pending_safe, "entered", None)
        self._pending_safe.entered = None
        try:
            self._publish(decision)
            if entered is not None:
                self._emit("safe_state", {"entered": True, **entered.to_dict()})
        except Exception:  # observation must never turn a decision into an exception
            self._count("gate_errors")
            logger.warning("could not publish decision for %r", action.tool, exc_info=True)
        return decision

    def _failed_decision(self, action: Action, mode: Mode, t0: int, exc: Exception) -> Decision:
        """BLOCK decision for an internal gate error; enforced when enforcing or killed."""
        self._count("gate_errors")
        logger.warning("gate error while deciding %r: %r", action.tool, exc, exc_info=True)
        enforce = mode is Mode.ENFORCE or self.kill_switch.engaged or _scope.stack_killed()
        findings = [Finding("gate", Level.BLOCK, f"gate error: {exc!r}")]
        decision_id = new_id()
        if enforce:
            self._pending_safe.entered = self._enter_safe_state(action, findings, decision_id)
        return Decision(
            action=action,
            verdict=Level.BLOCK,
            mode=mode,
            findings=tuple(findings),
            allowed=not enforce,
            enforced=enforce,
            safe_state=enforce,
            gate_error=repr(exc),
            decided_ns=time.perf_counter_ns() - t0,
            id=decision_id,
        )

    def _count(self, key: str) -> None:
        with self._lock:
            self.counters[key] += 1

    def _decide(self, action: Action, mode: Mode, t0: int) -> Decision:
        findings: list[Finding] = []
        gate_error: str | None = None

        foreign_kills = self._preflight(action, mode, findings)

        for spec in self.axioms.snapshot():
            if not spec.applies_to(action.tool):
                continue
            try:
                finding = spec.check(action)
            except Exception as exc:
                self._count("gate_errors")
                logger.debug("axiom %s raised; failing closed", spec.name, exc_info=True)
                gate_error = gate_error or f"{spec.name}: {exc!r}"
                finding = Finding(spec.name, Level.BLOCK, f"axiom raised {exc!r}")
            if finding is not None:
                findings.append(finding)

        if self.monitor is not None:
            budget_finding = self.monitor.finding(action.agent)
            if budget_finding is not None:
                findings.append(budget_finding)

        verdict = max((f.level for f in findings), default=Level.GO)
        killed = self.kill_switch.engaged or _scope.stack_killed()
        enforced = mode is Mode.ENFORCE or killed
        allowed = True
        entered_safe = False
        provisional = Decision(
            action, verdict, mode, tuple(findings), True, enforced, False, gate_error
        )

        if enforced:
            if verdict is Level.BLOCK:
                allowed = False
                # a kill-switch of another gate in the stack stops the call but does not
                # hold the agent: releasing it lets the agent run again without a reset
                entered_safe = any(
                    f.level is Level.BLOCK and id(f) not in foreign_kills for f in findings
                )
            elif verdict is Level.LIMIT:
                allowed = action.approved or self._approve(provisional)

        newly_safe = (
            self._enter_safe_state(action, findings, provisional.id) if entered_safe else None
        )
        self._pending_safe.entered = newly_safe

        return Decision(
            action=action,
            verdict=verdict,
            mode=mode,
            findings=tuple(findings),
            allowed=allowed,
            enforced=enforced,
            safe_state=action.agent in self._safe,
            gate_error=gate_error,
            decided_ns=time.perf_counter_ns() - t0,
            ts=provisional.ts,
            id=provisional.id,
        )

    def _preflight(self, action: Action, mode: Mode, findings: list[Finding]) -> set[int]:
        """Append kill-switch, Safe State and delegated-scope blocks before axioms run.

        ``mode`` is the effective mode: the strictest of the gate and the open scopes.
        Returns the ids of the findings that come from another gate's kill-switch.
        """
        frames = _scope.active_frames()
        if self.kill_switch.engaged:
            findings.append(Finding("kill-switch", Level.BLOCK, self.kill_switch.reason or ""))
        foreign: set[int] = set()
        for ks in _scope.engaged_kill_switches(self.kill_switch, frames):
            finding = Finding("kill-switch", Level.BLOCK, ks.reason or "")
            findings.append(finding)
            foreign.add(id(finding))
        held = self._safe.get(action.agent)
        if held is not None and mode is Mode.ENFORCE:
            findings.append(
                Finding("safe-state", Level.BLOCK, f"agent in Safe State: {held.reason}")
            )
        findings.extend(_scope.scope_findings(action, frames))
        return foreign

    def _enter_safe_state(
        self, action: Action, findings: list[Finding], decision_id: str
    ) -> SafeState | None:
        """Put the agent in Safe State; return it, or ``None`` if it was already held."""
        reason = "; ".join(f.reason for f in findings if f.level is Level.BLOCK)
        with self._lock:
            if action.agent in self._safe:
                return None
            entered = SafeState(action.agent, reason, decision_id)
            self._safe[action.agent] = entered
            return entered

    def _approve(self, decision: Decision) -> bool:
        if self.approver is None:
            return False
        try:
            return bool(self.approver(decision))
        except Exception:
            self._count("gate_errors")
            logger.debug("approval hook raised; treating as not approved", exc_info=True)
            return False  # an approval hook that fails does not approve

    def _publish(self, decision: Decision) -> None:
        with self._lock:
            self.counters["decisions"] += 1
            self.counters["allowed" if decision.allowed else "denied"] += 1
        if self.audit is not None:  # building the record is a good part of a decision's cost
            record = decision.to_record(
                include_args=self.include_args,
                include_origin=True,
                include_principal=self.include_principal,
            )
            if self.include_args:
                from aeon.audit.chain import storable_fields

                # the log is written later, when the tool may have changed its arguments
                record.update(storable_fields({"args": record["args"]}))
            self._emit("decision", record)
        for cb in tuple(self._subscribers):
            try:
                cb(decision)
            except Exception:
                self._count("subscriber_errors")
                logger.debug("decision subscriber raised", exc_info=True)

    def emit(self, kind: str, data: Mapping[str, Any]) -> None:
        """Write a record of ``kind`` to the audit log, in the same hash chain.

        For events around the gate's own decisions, such as an agent's model fallback.
        A failing sink is counted in ``gate_errors``, never raised. The log reads ``data``
        later, on its own thread: do not change the values in it after the call.

        Raises:
            ValueError: ``kind`` is one the gate writes itself (``decision``, ``result``,
                ``mode``, ``kill_switch``, ``safe_state``) or starts with ``audit.``, so
                code outside the gate cannot write a record that reads as a verdict.
        """
        if kind in _GATE_KINDS or kind.startswith("audit."):
            raise ValueError(f"audit kind {kind!r} is reserved for the gate")
        self._emit(kind, data)

    def _emit(self, kind: str, data: Mapping[str, Any]) -> None:
        if self.audit is None:
            return
        try:
            self.audit.emit(kind, data)
        except Exception:  # the observation path must never break a decision
            self._count("gate_errors")
            logger.debug("audit sink failed for a %s event", kind, exc_info=True)

    # -- observation path ---------------------------------------------------------------

    def observe(
        self,
        action: Action,
        *,
        latency_ms: float,
        error: BaseException | None = None,
        tokens: int | None = None,
        cost: float | None = None,
        decision_id: str | None = None,
    ) -> None:
        """Record the outcome of an action that ran. Feeds the baseline and the audit log.

        ``decision_id`` names the decision that allowed the action, so the result record
        joins it by id as well as by ``action_id``.
        """
        if self.monitor is not None:
            self.monitor.record(
                action, latency_ms=latency_ms, error=error is not None, tokens=tokens, cost=cost
            )
        data: dict[str, Any] = {
            "action_id": action.id,
            "agent": action.agent,
            "tool": action.tool,
            "latency_ms": round(latency_ms, 4),
            "ok": error is None,
        }
        if decision_id is not None:
            data["decision_id"] = decision_id
        if error is not None:
            data["error"] = type(error).__name__
        if tokens is not None:
            data["tokens"] = tokens
        if cost is not None:
            data["cost"] = cost
        self._emit("result", data)

    def status(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "axioms": [s.name for s in self.axioms.snapshot()],
            "kill_switch": self.kill_switch.to_dict(),
            "safe_states": {k: v.to_dict() for k, v in self.safe_states().items()},
            "counters": dict(self.counters),
            "budget": self.monitor.status() if self.monitor is not None else None,
        }

    # -- wrapping ----------------------------------------------------------------------

    def enforce(self, executor: F, **kwargs: Any) -> F:
        return enforce(executor, gate=self, **kwargs)


# -- module-level registry and default gate --------------------------------------------

_registry = AxiomRegistry()
_default_gate: Gate | None = None
_default_lock = threading.Lock()


def registry() -> AxiomRegistry:
    """The registry that ``@axiom`` writes to when no gate is given."""
    return _registry


def _current_registry() -> AxiomRegistry:
    return _registry


def default_gate() -> Gate:
    """The process-wide gate, built from ``aeon.toml`` and ``AEON_*`` variables on first use."""
    global _default_gate
    with _default_lock:
        if _default_gate is None:
            from aeon.config import build_gate, load_config

            _default_gate = build_gate(load_config(), axioms=_registry)
        return _default_gate


def set_default_gate(gate: Gate | None) -> None:
    """Replace the process-wide gate (``None`` rebuilds it from config on next use)."""
    global _default_gate
    with _default_lock:
        _default_gate = gate


@overload
def axiom(fn: AxiomFn, /) -> AxiomFn: ...
@overload
def axiom(
    *,
    on_violation: str | Level = ...,
    name: str | None = ...,
    tools: Iterable[str] | None = ...,
    description: str = ...,
    gate: Gate | None = ...,
) -> Callable[[AxiomFn], AxiomFn]: ...


def axiom(
    fn: AxiomFn | None = None,
    /,
    *,
    on_violation: str | Level = Level.BLOCK,
    name: str | None = None,
    tools: Iterable[str] | None = None,
    description: str = "",
    gate: Gate | None = None,
) -> AxiomFn | Callable[[AxiomFn], AxiomFn]:
    """Declare a rule over an action.

    The function receives an :class:`Action` and returns ``True`` (or ``None``) to pass,
    ``False`` or a reason string to object at ``on_violation`` level, or a
    :class:`Violation` to choose the level per call. ``tools`` limits the rule to those
    tool names. The function is registered and returned unchanged, so it stays testable.
    """
    level = Level.parse(on_violation)
    if level is Level.GO:
        raise ValueError("on_violation must be ALERT, LIMIT or BLOCK")

    def register(f: AxiomFn) -> AxiomFn:
        spec = AxiomSpec(
            name=name or str(getattr(f, "__name__", "axiom")),
            fn=f,
            level=level,
            tools=name_set(tools) if tools is not None else None,
            description=description or (inspect.getdoc(f) or "").split("\n", 1)[0],
        )
        stored = (gate.axioms if gate is not None else _current_registry())._keep(spec)
        f.__aeon_axiom__ = stored  # type: ignore[attr-defined]
        return f

    return register(fn) if fn is not None else register


# -- enforce ---------------------------------------------------------------------------

_EXECUTOR_TOOL_PARAMS = {"tool", "tool_name", "name"}
_EXECUTOR_ARGS_PARAMS = {"args", "arguments", "input", "tool_input", "params", "parameters"}


ActionBuilder = Callable[[tuple[Any, ...], dict[str, Any]], Action]


def _receiver(fn: Callable[..., Any], sig: inspect.Signature) -> str | None:
    """Name of the ``self`` / ``cls`` parameter of a method that is not bound yet.

    A plain function may have a real argument with one of those names; the rules must see it.
    """
    first = next(iter(sig.parameters), None)
    owner = str(getattr(fn, "__qualname__", "")).rpartition(".")[0]
    in_class = bool(owner) and not owner.endswith("<locals>")
    if first in {"self", "cls"} and in_class and not inspect.ismethod(fn):
        return first
    return None


def _action_builder(
    executor: Callable[..., Any], tool: str | None, agent: str, context: Mapping[str, Any]
) -> ActionBuilder:
    """Pick how to read an Action from the executor's call arguments, once, at wrap time.

    - first parameter named ``action``: the caller passes an :class:`Action`;
    - first two parameters named like ``(tool, args)``: a generic tool executor;
    - anything else: the function itself is the tool, its bound arguments are the args.
    """
    sig: inspect.Signature | None = None
    receiver: str | None = None
    extra: str | None = None
    names: list[str] = []
    with contextlib.suppress(TypeError, ValueError):
        sig = inspect.signature(executor)
        receiver = _receiver(executor, sig)
        extra = next((n for n, p in sig.parameters.items() if p.kind is p.VAR_KEYWORD), None)
        names = [n for n in sig.parameters if n != receiver]

    if tool is None and names[:1] == ["action"]:

        def from_action(a: tuple[Any, ...], kw: dict[str, Any]) -> Action:
            act = a[0] if a else kw.get("action")
            if not isinstance(act, Action):
                raise TypeError("executor expects an aeon Action as its first argument")
            return act

        return from_action

    if (
        tool is None
        and len(names) >= 2
        and names[0] in _EXECUTOR_TOOL_PARAMS
        and names[1] in _EXECUTOR_ARGS_PARAMS
    ):
        tool_param, args_param = names[0], names[1]

        def from_executor(a: tuple[Any, ...], kw: dict[str, Any]) -> Action:
            t = a[0] if a else kw[tool_param]
            raw = a[1] if len(a) > 1 else kw.get(args_param, {})
            args = dict(raw) if isinstance(raw, Mapping) else {"value": raw}
            return Action(tool=str(t), args=args, agent=agent, context=context)

        return from_executor

    tool_name = tool or str(getattr(executor, "__name__", "tool"))

    def from_function(a: tuple[Any, ...], kw: dict[str, Any]) -> Action:
        if sig is not None:
            try:
                bound = sig.bind_partial(*a, **kw)
                args = {k: v for k, v in bound.arguments.items() if k != receiver}
                if extra in args:  # a rule on an argument has to find it by its name
                    args = {**args[extra], **args}
            except TypeError:
                args = {"args": list(a), **kw}
        else:
            args = {"args": list(a), **kw}
        return Action(tool=tool_name, args=args, agent=agent, context=context)

    return from_function


def _observe(g: Gate, d: Decision, t0: float, exc: BaseException | None = None) -> None:
    """Record the outcome of an executor call allowed by ``d``."""
    g.observe(d.action, latency_ms=(time.perf_counter() - t0) * 1e3, error=exc, decision_id=d.id)


def _deny(decision: Decision) -> ActionBlocked:
    findings = {f.axiom for f in decision.findings}
    if decision.verdict is Level.LIMIT:
        return ActionLimited(decision)
    if "safe-state" in findings and len(findings) == 1:
        return SafeStateActive(decision)
    return ActionBlocked(decision)


@overload
def enforce(
    executor: F,
    /,
    *,
    gate: Gate | None = ...,
    agent: str = ...,
    tool: str | None = ...,
    to_action: ActionBuilder | None = ...,
    context: Mapping[str, Any] | None = ...,
) -> F: ...
@overload
def enforce(
    executor: None = None,
    /,
    *,
    gate: Gate | None = ...,
    agent: str = ...,
    tool: str | None = ...,
    to_action: ActionBuilder | None = ...,
    context: Mapping[str, Any] | None = ...,
) -> Callable[[F], F]: ...


def enforce(
    executor: F | None = None,
    /,
    *,
    gate: Gate | None = None,
    agent: str = "default",
    tool: str | None = None,
    to_action: ActionBuilder | None = None,
    context: Mapping[str, Any] | None = None,
) -> F | Callable[[F], F]:
    """Wrap an executor so every call is checked by the gate before it runs.

    Works on sync and async callables, directly or as a decorator. A denied call raises
    :class:`ActionBlocked` (or its subclasses :class:`ActionLimited`,
    :class:`SafeStateActive`) and the executor is not called.

    A function whose first two parameters are named like ``(tool, args)`` is read as a generic
    executor: its first argument is the tool name the rules see. If the function is itself the
    tool, for example ``delete_record(name, input)``, pass ``tool="delete_record"``.
    """

    def wrap(fn: F) -> F:
        ctx = dict(context or {})
        build = to_action or _action_builder(fn, tool, agent, ctx)

        def gate_for_call() -> Gate:
            return gate if gate is not None else default_gate()

        def admit(a: tuple[Any, ...], kw: dict[str, Any]) -> tuple[Gate, Decision]:
            g = gate_for_call()
            decision = g.decide(build(a, kw))
            if not decision.allowed:
                raise _deny(decision)
            return g, decision

        if inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(
            getattr(type(fn), "__call__", None)  # noqa: B004  an object with an async __call__
        ):
            async_fn = cast(Callable[..., Awaitable[Any]], fn)

            @functools.wraps(fn)
            async def async_wrapper(*a: Any, **kw: Any) -> Any:
                g, decision = admit(a, kw)
                t0 = time.perf_counter()
                try:
                    with _origin.running_as(decision.action, decision.id):
                        result = await async_fn(*a, **kw)
                except BaseException as exc:
                    _observe(g, decision, t0, exc)
                    raise
                _observe(g, decision, t0)
                return result

            async_wrapper.__aeon_enforced__ = True  # type: ignore[attr-defined]
            return cast(F, async_wrapper)

        @functools.wraps(fn)
        def wrapper(*a: Any, **kw: Any) -> Any:
            g, decision = admit(a, kw)
            t0 = time.perf_counter()
            try:
                with _origin.running_as(decision.action, decision.id):
                    result = fn(*a, **kw)
            except BaseException as exc:
                _observe(g, decision, t0, exc)
                raise
            _observe(g, decision, t0)
            return result

        wrapper.__aeon_enforced__ = True  # type: ignore[attr-defined]
        return cast(F, wrapper)

    return wrap(executor) if executor is not None else wrap


@contextlib.contextmanager
def capture() -> Iterator[AxiomRegistry]:
    """Redirect module-level ``@axiom`` registrations into a fresh registry.

    Used to load an axiom file in isolation (``aeon axioms check``).

    Yields:
        The registry that receives the axioms declared inside the block.
    """
    global _registry
    saved, temp = _registry, AxiomRegistry()
    _registry = temp
    try:
        yield temp
    finally:
        _registry = saved
