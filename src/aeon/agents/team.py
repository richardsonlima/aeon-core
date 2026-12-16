"""A team: a coordinator agent that delegates tasks to member agents.

Each member becomes a tool of the coordinator (``delegate_to_<name>``), so delegation is
itself a gated, audited tool call: an axiom can deny delegating to a member, and the
kill-switch of the team's gate stops new delegations and every tool call a member makes,
whatever gate the member uses. Members keep their own tools and gates. A ``scope`` or
``scopes`` limits what the members may do: it is checked by every gate the member's calls
go through, and it can only narrow what the team itself may do.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from aeon.adapters.plain import ToolBox
from aeon.agents.loop import Agent, RunOutput
from aeon.agents.models import Model
from aeon.axioms import Gate, Scope, _origin, _scope

__all__ = ["Team"]


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_")
    return slug or "member"


class Team:
    """A coordinator model and the member agents it can hand tasks to.

    Args:
        members: The member agents. Their ``name`` and ``role`` describe them to the
            coordinator.
        model: The coordinator's model, as for :class:`Agent`.
        name: The team's name (the coordinator's agent name in the gate).
        instructions: How the coordinator should work, for example "hear both sides,
            then synthesize a recommendation".
        gate: The gate for delegation calls. It is not passed to the members, but its
            kill-switch stops their tool calls too.
        scope: A ceiling for every member: what a member does is checked against it as well
            as against its own gate. It does not apply to the coordinator, so the delegate
            tools stay callable.
        scopes: Per-member scopes by member name, narrowed with ``scope``. With either
            set, the team gate's mode is also the least strict mode for the members.
        **agent_options: Passed to the coordinator :class:`Agent` (``client``, ``db``,
            ``session_id``, ``max_steps``, ``request``, ``debug``...).

    Raises:
        ValueError: No members, two members with the same name, ``scopes`` names an
            agent that is not a member, or two ``scopes`` keys name the same member.
    """

    def __init__(
        self,
        members: Sequence[Agent],
        model: str | Model,
        *,
        name: str = "team",
        instructions: str | Sequence[str] | None = None,
        gate: Gate | None = None,
        scope: Scope | None = None,
        scopes: Mapping[str, Scope] | None = None,
        **agent_options: Any,
    ) -> None:
        if not members:
            raise ValueError("a team needs at least one member")
        self.members = {_slug(m.name): m for m in members}
        if len(self.members) != len(members):
            raise ValueError("team members need distinct names")
        self._scopes = self._member_scopes(scope, scopes)
        # one counter per member for the life of the team, so max_calls spans delegations
        self._counters = {
            slug: _scope._Counter() for slug, s in self._scopes.items() if s.max_calls is not None
        }
        box = ToolBox(gate=gate, agent=name)
        for slug, member in self.members.items():
            box.add(f"delegate_to_{slug}", self._delegate(slug, member))
        roster = "\n".join(
            f"- {m.name}: {m.role or 'no role given'} (tool delegate_to_{s})"
            for s, m in self.members.items()
        )
        own = [instructions] if isinstance(instructions, str) else list(instructions or [])
        system = [
            "You coordinate a team. Hand tasks to members with their delegate tools, "
            "then combine what they report into the final answer.",
            f"Members:\n{roster}",
            *own,
        ]
        self.coordinator = Agent(model, box, name=name, instructions=system, **agent_options)
        self.name = name
        self.member_runs: list[RunOutput] = []

    def __repr__(self) -> str:
        return f"Team({self.name!r}, members={list(self.members)})"

    def _member_scopes(
        self, scope: Scope | None, scopes: Mapping[str, Scope] | None
    ) -> dict[str, Scope]:
        """The scope of each member that has one: the team ceiling narrowed by its own."""
        by_slug: dict[str, Scope] = {}
        for key, given in (scopes or {}).items():
            if _slug(key) in by_slug:
                raise ValueError(f"scopes has two entries for the member {_slug(key)!r}")
            by_slug[_slug(key)] = given
        unknown = sorted(key for key in (scopes or {}) if _slug(key) not in self.members)
        if unknown:
            raise ValueError(f"scopes names agents that are not members: {', '.join(unknown)}")
        result: dict[str, Scope] = {}
        for slug in self.members:
            own = by_slug.get(slug)
            if scope is not None:
                result[slug] = scope if own is None else scope.narrow(own)
            elif own is not None:
                result[slug] = own
        return result

    def _frame(self, slug: str, member: Agent) -> contextlib.AbstractContextManager[Any]:
        """Open the member level: the team gate kill-switch always, scope and mode if set."""
        own = self._scopes.get(slug)
        return _scope._open(
            own if own is not None else Scope(),
            member.name,
            self.coordinator.gate,
            own is not None,
            self._counters.get(slug),
        )

    def _delegation_event(self, kind: str, member: Agent, **extra: Any) -> None:
        """Write ``delegation.start`` or ``delegation.end`` to the team gate's audit log."""
        current = _origin.running()
        parent = current[1] if current is not None else None
        origin = current[0].origin if current is not None else None
        data: dict[str, Any] = {
            "agent": member.name,
            "by": self.name,
            "parent_decision_id": parent,
            "chain_id": (origin.chain_id if origin is not None else None) or parent,
            **extra,
        }
        self.coordinator.gate.emit(kind, data)

    def _delegate(self, slug: str, member: Agent) -> Callable[[str], str]:
        def report(out: RunOutput) -> str:
            self.member_runs.append(out)
            if out.status == "completed":
                return out.content if isinstance(out.content, str) else str(out.content)
            return f"[{member.name} stopped: {out.stop_reason}]"

        def delegate(task: str) -> str:
            self._delegation_event("delegation.start", member)
            status = "error"
            try:
                with self._frame(slug, member):
                    out = member.run(task)
                status = str(out.status)
            finally:
                self._delegation_event("delegation.end", member, status=status)
            return report(out)

        async def adelegate(task: str) -> str:
            self._delegation_event("delegation.start", member)
            status = "error"
            try:
                with self._frame(slug, member):
                    out = await member.arun(task)
                status = str(out.status)
            finally:
                self._delegation_event("delegation.end", member, status=status)
            return report(out)

        delegate.__doc__ = f"Hand a task to {member.name}. {member.role or ''}".strip()
        # under arun() the member runs with arun() on the caller's event loop, so an
        # async client keeps its loop
        delegate.aeon_async = adelegate  # type: ignore[attr-defined]
        return delegate

    def run(self, input: str | Sequence[Any], **kwargs: Any) -> Any:  # noqa: A002
        """Run the coordinator; see :meth:`Agent.run`."""
        self.member_runs = []
        return self.coordinator.run(input, **kwargs)

    def arun(self, input: str | Sequence[Any], **kwargs: Any) -> Any:  # noqa: A002
        """Async :meth:`run`; see :meth:`Agent.arun`.

        Members run with their own ``arun`` on the caller's event loop, so an async
        client works in a member too. One team object keeps one ``member_runs`` list:
        run a team one run at a time.
        """
        self.member_runs = []
        return self.coordinator.arun(input, **kwargs)

    def continue_run(
        self, run: RunOutput, approve: bool | Mapping[str, bool] = True, **kwargs: Any
    ) -> Any:
        """Resume a paused coordinator run; see :meth:`Agent.continue_run`."""
        return self.coordinator.continue_run(run, approve, **kwargs)

    def acontinue_run(
        self, run: RunOutput, approve: bool | Mapping[str, bool] = True, **kwargs: Any
    ) -> Any:
        """Async :meth:`continue_run`."""
        return self.coordinator.acontinue_run(run, approve, **kwargs)

    def print_response(self, input: str | Sequence[Any], **kwargs: Any) -> RunOutput:  # noqa: A002
        """Run and print the delegations and the final answer."""
        self.member_runs = []
        return self.coordinator.print_response(input, **kwargs)
