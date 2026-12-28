"""Value types of the decision path: actions, verdicts, violations and decisions."""

from __future__ import annotations

import enum
import functools
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from aeon._util import digest, new_id, text_of, utc_now_iso


class Level(enum.IntEnum):
    """Autonomy levels, ordered by severity.

    ``GO`` means no rule objected. ``ALERT`` records and never interferes. ``LIMIT``
    restricts (the action needs approval and does not run without it). ``BLOCK`` stops
    the action and moves the agent to its Safe State.
    """

    GO = 0
    ALERT = 1
    LIMIT = 2
    BLOCK = 3

    @classmethod
    def parse(cls, value: str | Level) -> Level:
        if isinstance(value, Level):
            return value
        try:
            return cls[value.strip().upper()]
        except KeyError:
            allowed = ", ".join(m.name for m in cls if m is not cls.GO)
            raise ValueError(f"unknown level {value!r}; expected one of {allowed}") from None


# Public aliases so `from aeon.axioms import ALERT, LIMIT, BLOCK` works.
GO = Level.GO
ALERT = Level.ALERT
LIMIT = Level.LIMIT
BLOCK = Level.BLOCK


class Mode(str, enum.Enum):
    """``shadow`` decides and records but never enforces. ``enforce`` applies the verdict."""

    SHADOW = "shadow"
    ENFORCE = "enforce"

    @classmethod
    def parse(cls, value: str | Mode) -> Mode:
        if isinstance(value, Mode):
            return value
        try:
            return cls(value.strip().lower())
        except ValueError:
            raise ValueError(f"unknown mode {value!r}; expected 'shadow' or 'enforce'") from None


def name_set(names: str | Iterable[str]) -> frozenset[str]:
    """``names`` as a set. A single string is one name, not a collection of letters.

    ``Iterable[str]`` accepts a string, so no type checker catches ``deny_tools("rm")``.
    """
    return frozenset((names,)) if isinstance(names, str) else frozenset(names)


BOUNDARIES = frozenset({"local", "mcp", "subagent", "a2a"})


def _key_text(key: object) -> str:
    try:
        return str(key)
    except Exception:
        return text_of(key, 200)


@dataclass(frozen=True)
class Hop:
    """One step of a delegation chain: the decision that let ``agent`` call ``tool``."""

    agent: str
    decision_id: str
    tool: str

    def to_dict(self) -> dict[str, str]:
        return {"agent": self.agent, "decision_id": self.decision_id, "tool": self.tool}


@dataclass(frozen=True)
class Origin:
    """Where an action comes from: the root agent and the decisions that led to it.

    The gate fills it in when an action arrives without one, from the action that is
    running in the current context (see :func:`aeon.axioms.enforce`).

    Args:
        originator: The agent at the root of the chain.
        chain: The hops from the originator to the agent that called this one, oldest
            first. At most the last 16 are kept; ``depth`` counts them all.
        chain_id: The decision id at the root of the chain. ``None`` for a root action:
            its own decision id is the chain id.
        principal: Who asked for the run (a user or a session), if the caller says so.
            Recorded as a sha256 digest unless the gate sets ``include_principal``.
        depth: How many hops lead to this action. Defaults to ``len(chain)``.
        declared: The chain was sent by a remote caller (the runtime endpoint or the MCP
            server) and not observed by this process. It is recorded, never verified.
    """

    originator: str
    chain: tuple[Hop, ...] = ()
    chain_id: str | None = None
    principal: str | None = None
    depth: int | None = None
    declared: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "chain", tuple(self.chain))
        if self.depth is None:
            object.__setattr__(self, "depth", len(self.chain))
        elif self.depth < len(self.chain):
            raise ValueError("depth cannot be smaller than the number of hops in chain")

    @property
    def parent_decision_id(self) -> str | None:
        """The decision that opened this level, or ``None`` at the root."""
        return self.chain[-1].decision_id if self.chain else None

    @property
    def truncated(self) -> bool:
        """Whether older hops were dropped from ``chain``."""
        return (self.depth or 0) > len(self.chain)


@functools.lru_cache(maxsize=256)
def _root_origin(agent: str) -> Origin:
    """The origin of a root action. Shared: it never changes and building one is slow."""
    return Origin(agent)


@dataclass(frozen=True)
class Action:
    """One action an agent is about to take: a tool name plus its arguments.

    ``approved`` is set by a human or an approval hook. ``context`` carries anything an
    axiom may need (the user's request, the step number, the environment). ``boundary``
    names the trust boundary the action crosses (``local``, ``mcp``, ``subagent`` or
    ``a2a``). ``origin`` is filled in by the gate when left ``None``.
    """

    tool: str
    args: Mapping[str, Any] = field(default_factory=dict)
    agent: str = "default"
    approved: bool = False
    context: Mapping[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=new_id)
    boundary: str = "local"
    origin: Origin | None = None

    def __post_init__(self) -> None:
        if self.boundary not in BOUNDARIES:
            known = ", ".join(sorted(BOUNDARIES))
            raise ValueError(f"unknown boundary {self.boundary!r}; expected one of {known}")

    def args_digest(self) -> str:
        return digest(dict(self.args))

    def with_approval(self, approved: bool = True) -> Action:
        return replace(self, approved=approved)


@dataclass(frozen=True)
class Violation:
    """What an axiom returns to object to an action. ``level`` overrides the axiom default."""

    reason: str
    level: Level | None = None


@dataclass(frozen=True)
class Finding:
    """One axiom's objection, as recorded in a decision."""

    axiom: str
    level: Level
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"axiom": self.axiom, "level": self.level.name, "reason": self.reason}


@dataclass(frozen=True)
class Decision:
    """The gate's answer for one action.

    ``verdict`` is what the rules concluded. ``enforced`` says whether that verdict was
    applied (false in shadow mode). ``allowed`` says whether the action may run.
    """

    action: Action
    verdict: Level
    mode: Mode
    findings: tuple[Finding, ...]
    allowed: bool
    enforced: bool
    safe_state: bool
    gate_error: str | None = None
    decided_ns: int = 0
    ts: str = field(default_factory=utc_now_iso)
    id: str = field(default_factory=new_id)
    scope_sha256: str | None = None

    @property
    def reasons(self) -> list[str]:
        return [f.reason for f in self.findings]

    @property
    def chain_id(self) -> str:
        """The decision id at the root of this action's delegation chain."""
        origin = self.action.origin
        return (origin.chain_id if origin is not None else None) or self.id

    def to_record(
        self,
        *,
        include_args: bool = False,
        include_origin: bool = False,
        include_principal: bool = False,
    ) -> dict[str, Any]:
        """The audit form. Arguments are digested unless ``include_args`` is set.

        ``include_origin`` adds the delegation fields the audit log records (boundary,
        originator, principal, parent decision, chain id, chain, depth, scope digest).
        The principal is a sha256 digest unless ``include_principal`` is set.
        """
        rec: dict[str, Any] = {
            "decision_id": self.id,
            "action_id": self.action.id,
            "agent": self.action.agent,
            "tool": self.action.tool,
            "arg_keys": sorted(map(_key_text, self.action.args)),
            "args_sha256": self.action.args_digest(),
            "approved": self.action.approved,
            "verdict": self.verdict.name,
            "mode": self.mode.value,
            "allowed": self.allowed,
            "enforced": self.enforced,
            "safe_state": self.safe_state,
            "findings": [f.to_dict() for f in self.findings],
            "decided_ns": self.decided_ns,
            "decided_at": self.ts,
        }
        if include_args:
            rec["args"] = dict(self.action.args)
        if self.gate_error:
            rec["gate_error"] = self.gate_error
        if include_origin:
            rec.update(self._origin_fields(include_principal))
        return rec

    def _origin_fields(self, include_principal: bool) -> dict[str, Any]:
        action = self.action
        agent = action.agent
        # only a plain str is a safe cache key: other types may compare equal and differ
        root = _root_origin(agent) if type(agent) is str else Origin(agent)
        origin = action.origin or root
        principal = origin.principal
        if principal is not None and not include_principal:
            principal = "sha256:" + digest(principal)
        fields: dict[str, Any] = {
            "boundary": action.boundary,
            "originator": origin.originator,
            "principal": principal,
            "parent_decision_id": origin.parent_decision_id,
            "chain_id": self.chain_id,
            "chain": [hop.to_dict() for hop in origin.chain],
            "depth": origin.depth,
            "scope_sha256": self.scope_sha256,
            "remote": None,
        }
        if origin.truncated:
            fields["truncated"] = True
        if origin.declared:
            fields["chain_declared"] = True
        return fields


class AeonError(Exception):
    """Base class for errors raised by Æon."""


class ActionBlocked(AeonError):
    """Raised by an enforced executor when the gate blocks an action."""

    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        why = "; ".join(decision.reasons) or decision.gate_error or "blocked"
        super().__init__(f"Æon blocked {decision.action.tool!r} ({decision.verdict.name}): {why}")


class ActionLimited(ActionBlocked):
    """Raised when a LIMIT verdict was not approved. The agent stays out of Safe State."""


class SafeStateActive(ActionBlocked):
    """Raised when an agent already in Safe State attempts another action."""
