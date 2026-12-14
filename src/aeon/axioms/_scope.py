"""Delegated scope: what a delegate may do can only keep or narrow what its delegator may do.

A :class:`Scope` is an immutable description of limits (tools, depth, number of calls,
minimum mode). :func:`delegated` pushes one onto a stack held in a ``ContextVar``; every
:meth:`Gate.decide <aeon.axioms.Gate.decide>` in that context checks **every** level of the
stack, so an action is allowed only when all levels allow it. Nothing below a level can
undo its BLOCK, whatever gate the delegate uses and whether or not the action is approved.

The scope reaches a delegate through the context, not through its arguments, so it holds
only inside the process, in the context that opened it (``asyncio`` tasks and
``asyncio.to_thread`` copy the context; a bare ``threading.Thread`` does not).
"""

from __future__ import annotations

import contextlib
import contextvars
import inspect
import sys
import threading
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from aeon.axioms._types import Action, Finding, Level, Mode

if TYPE_CHECKING:
    from aeon.axioms._gate import Gate, KillSwitch

__all__ = ["Envelope", "Scope", "current_envelope", "delegated"]

_RANK: dict[Mode | None, int] = {None: 0, Mode.SHADOW: 1, Mode.ENFORCE: 2}


def _optional_limit(name: str, value: int | None) -> None:
    if value is not None and (value is True or value is False or value < 0):
        raise ValueError(f"{name} must be a non-negative integer or None, got {value!r}")


def _names(label: str, value: Any) -> frozenset[str]:
    if isinstance(value, str):
        raise TypeError(f"{label} must be a collection of tool names, not a string")
    return frozenset(value)


def _tighter(a: int | None, b: int | None) -> int | None:
    """The smaller limit; ``None`` means no limit."""
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def _limit_within(inner: int | None, outer: int | None) -> bool:
    return outer is None or (inner is not None and inner <= outer)


@dataclass(frozen=True)
class Scope:
    """Limits on what a delegate may do. Only exact tool names; no wildcards.

    ``None`` in a field means "this level does not restrict it". The tools a scope
    permits are ``tools - deny`` (every tool when ``tools`` is ``None``). Deny always wins.

    Args:
        tools: The tools the delegate may call, or ``None`` for no allow-list.
        deny: Tools the delegate may never call.
        max_depth: The deepest delegation level allowed, counting delegation frames from
            the outermost one (``0`` allows no delegation at all).
        max_calls: The most decisions the gate may take for actions inside this scope,
            blocked ones included. The call after the last is a BLOCK.
        mode: The least strict mode for actions inside this scope: ``enforce`` makes
            every gate in the context enforce, ``shadow`` only records.

    Raises:
        ValueError: A limit is negative or not an integer.
        TypeError: ``tools`` or ``deny`` is a string instead of a collection.
    """

    tools: frozenset[str] | None = None
    deny: frozenset[str] = frozenset()
    max_depth: int | None = None
    max_calls: int | None = None
    mode: Mode | None = None

    def __post_init__(self) -> None:
        if self.tools is not None:
            object.__setattr__(self, "tools", _names("tools", self.tools))
        object.__setattr__(self, "deny", _names("deny", self.deny))
        if self.mode is not None:
            object.__setattr__(self, "mode", Mode.parse(self.mode))
        _optional_limit("max_depth", self.max_depth)
        _optional_limit("max_calls", self.max_calls)

    def permits(self, tool: str) -> bool:
        """Whether ``tool`` is allowed by this scope alone."""
        return (self.tools is None or tool in self.tools) and tool not in self.deny

    def narrow(self, other: Scope) -> Scope:
        """The scope that is within both ``self`` and ``other``.

        Tools are intersected, ``deny`` is united, the smaller limit wins and the stricter
        mode wins. The result never permits what either side forbids.
        """
        if self.tools is None:
            tools = other.tools
        elif other.tools is None:
            tools = self.tools
        else:
            tools = self.tools & other.tools
        mode = self.mode if _RANK[self.mode] >= _RANK[other.mode] else other.mode
        return Scope(
            tools=tools,
            deny=self.deny | other.deny,
            max_depth=_tighter(self.max_depth, other.max_depth),
            max_calls=_tighter(self.max_calls, other.max_calls),
            mode=mode,
        )

    def is_within(self, other: Scope) -> bool:
        """Whether everything this scope permits, ``other`` permits too, with limits no looser.

        A preorder: reflexive and transitive. Two scopes within each other permit the
        same tools and carry the same limits.
        """
        if other.tools is None:
            if self.tools is None:
                tools_ok = other.deny <= self.deny
            else:
                tools_ok = not ((self.tools - self.deny) & other.deny)
        elif self.tools is None:
            tools_ok = False
        else:
            tools_ok = (self.tools - self.deny) <= (other.tools - other.deny)
        return (
            tools_ok
            and _limit_within(self.max_depth, other.max_depth)
            and _limit_within(self.max_calls, other.max_calls)
            and _RANK[self.mode] >= _RANK[other.mode]
        )

    def to_dict(self) -> dict[str, Any]:
        """A canonical, JSON-ready form: sorted names, so equal scopes give equal output."""
        return {
            "tools": None if self.tools is None else sorted(self.tools),
            "deny": sorted(self.deny),
            "max_depth": self.max_depth,
            "max_calls": self.max_calls,
            "mode": None if self.mode is None else self.mode.value,
        }


@dataclass(frozen=True)
class Envelope:
    """A read-only view of the scopes active in the current context, outermost first."""

    frames: tuple[Scope, ...]

    @property
    def depth(self) -> int:
        """How many delegation levels are open."""
        return len(self.frames)

    def effective(self) -> Scope:
        """Every level narrowed together: what an action must satisfy to pass them all."""
        result = Scope()
        for scope in self.frames:
            result = result.narrow(scope)
        return result


class _Counter:
    """Decisions counted for a scope. Shared by the frames of one member across delegations."""

    __slots__ = ("_count", "_lock", "_seen")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0
        self._seen: dict[str, int] = {}

    def ordinal(self, action_id: str, limit: int) -> int:
        """The position of this action among the decisions counted.

        An action id is counted once: a second gate deciding the same action reuses the
        position, so it neither spends the budget twice nor changes its own answer. Only
        the first ``limit`` ids are kept; later ones are over the limit whatever their id.
        """
        with self._lock:
            known = self._seen.get(action_id)
            if known is None:
                self._count += 1
                known = self._count
                if known <= limit:
                    self._seen[action_id] = known
            return known


class _Frame:
    """One open delegation level: its scope, who opened it and its call counter."""

    __slots__ = ("agent", "counter", "gate", "propagate_mode", "scope")

    def __init__(
        self,
        scope: Scope,
        agent: str,
        gate: Gate | None,
        propagate_mode: bool,
        counter: _Counter | None = None,
    ) -> None:
        self.scope = scope
        self.agent = agent
        self.gate = gate
        self.propagate_mode = propagate_mode
        self.counter = counter or _Counter()

    def kill_switch(self) -> KillSwitch | None:
        return self.gate.kill_switch if self.gate is not None else None

    def mode(self) -> Mode | None:
        """The strictest mode this frame asks for."""
        mode = self.scope.mode
        if self.propagate_mode and self.gate is not None and _RANK[self.gate.mode] > _RANK[mode]:
            mode = self.gate.mode
        return mode


_STACK: contextvars.ContextVar[tuple[_Frame, ...]] = contextvars.ContextVar(
    "aeon_delegated_scopes", default=()
)


def current_envelope() -> Envelope | None:
    """The scopes active in this context, or ``None`` outside any :func:`delegated` block."""
    frames = _STACK.get()
    if not frames:
        return None
    return Envelope(tuple(f.scope for f in frames))


# -- what the gate asks ---------------------------------------------------------------------


def active_frames() -> tuple[_Frame, ...]:
    return _STACK.get()


def effective_mode(base: Mode, frames: Sequence[_Frame]) -> Mode:
    """The strictest of the gate's own mode and every frame's."""
    for frame in frames:
        wanted = frame.mode()
        if wanted is not None and _RANK[wanted] > _RANK[base]:
            base = wanted
    return base


def engaged_kill_switches(own: KillSwitch, frames: Sequence[_Frame]) -> list[KillSwitch]:
    """The kill-switches engaged in the stack, other than the deciding gate's own."""
    found: list[KillSwitch] = []
    for frame in frames:
        ks = frame.kill_switch()
        if ks is not None and ks is not own and ks.engaged and ks not in found:
            found.append(ks)
    return found


def stack_killed() -> bool:
    """Whether any kill-switch in the current stack is engaged. Never raises."""
    try:
        return any((ks := f.kill_switch()) is not None and ks.engaged for f in _STACK.get())
    except Exception:
        return True  # fail closed


def scope_findings(action: Action, frames: Sequence[_Frame]) -> list[Finding]:
    """BLOCK findings for every level of the stack that forbids ``action``."""
    findings: list[Finding] = []
    depth = len(frames)
    for frame in frames:
        scope = frame.scope
        if not scope.permits(action.tool):
            findings.append(
                Finding(
                    "scope",
                    Level.BLOCK,
                    f"tool {action.tool!r} is outside the scope delegated to {frame.agent!r}",
                )
            )
        if scope.max_depth is not None and depth > scope.max_depth:
            findings.append(
                Finding(
                    "scope-depth",
                    Level.BLOCK,
                    f"delegation depth {depth} exceeds max_depth {scope.max_depth} "
                    f"set for {frame.agent!r}",
                )
            )
        if scope.max_calls is not None:
            position = frame.counter.ordinal(action.id, scope.max_calls)
            if position > scope.max_calls:
                findings.append(
                    Finding(
                        "scope-calls",
                        Level.BLOCK,
                        f"call {position} exceeds max_calls {scope.max_calls} "
                        f"set for {frame.agent!r}",
                    )
                )
    return findings


# -- opening a level ------------------------------------------------------------------------

_GENERATOR_FLAGS = inspect.CO_GENERATOR | inspect.CO_ASYNC_GENERATOR


def _refuse_generators() -> None:
    """Refuse to open a level from inside a generator.

    A ``yield`` inside the block would hand control back to the caller with the scope
    still pushed, so the caller would run inside a scope it never opened. A coroutine
    that awaits is fine: each task has its own context.
    """
    frame: Any = sys._getframe(2)
    while frame is not None and frame.f_code.co_filename == contextlib.__file__:
        frame = frame.f_back
    if frame is not None and frame.f_code.co_flags & _GENERATOR_FLAGS:
        raise RuntimeError(
            "delegated() cannot be used inside a generator: a yield would leak the scope "
            "to the caller. Open it in a plain function or a coroutine."
        )


@contextlib.contextmanager
def _open(
    scope: Scope,
    agent: str,
    gate: Gate | None,
    propagate_mode: bool,
    counter: _Counter | None = None,
) -> Iterator[Envelope]:
    _refuse_generators()
    frame = _Frame(scope, agent, gate, propagate_mode, counter)
    token = _STACK.set((*_STACK.get(), frame))
    leaving_with_error = False
    try:
        yield Envelope(tuple(f.scope for f in _STACK.get()))
    except BaseException:
        leaving_with_error = True
        raise
    finally:
        try:
            _STACK.reset(token)
        except ValueError:
            if not leaving_with_error:  # never mask the error that is leaving the block
                raise RuntimeError(
                    "delegated() was closed in a different context than it opened"
                ) from None


def delegated(
    scope: Scope, *, agent: str, gate: Gate | None = None
) -> contextlib.AbstractContextManager[Envelope]:
    """Open a delegation level: inside the block, every gate also checks ``scope``.

    The level is added to the ones already open, so what the delegate may do is what every
    level permits together, never more than its delegator. Use it in a plain function or a
    coroutine, never around a ``yield``.

    Args:
        scope: The limits for the delegate.
        agent: Who the scope is delegated to; named in the findings.
        gate: The delegator's gate. Its kill-switch stops the delegate too, and its mode
            is the least strict mode for the delegate.

    Returns:
        A context manager that yields the read-only :class:`Envelope` now in force.

    Raises:
        RuntimeError: On entering from a generator, or on leaving in another context.
    """
    return _open(scope, agent, gate, True)
