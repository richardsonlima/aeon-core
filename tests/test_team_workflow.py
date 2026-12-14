"""Tests for Team and Workflow."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest

from aeon.agents import Agent, Step, Team, Workflow
from aeon.axioms import (
    Action,
    Decision,
    Gate,
    Level,
    Mode,
    Scope,
    current_envelope,
    default_gate,
    delegated,
    set_default_gate,
)
from aeon.axioms.builtin import deny_tools, require_approval
from aeon.baseline import Budget, Monitor
from tests.test_agent_sdk import Report, Script, call, delete_file, say

# -- team --------------------------------------------------------------------------------


def test_team_delegates_through_the_gate() -> None:
    bull = Agent("m", name="Bull", role="argue for", client=Script(say("buy")))
    bear = Agent("m", name="Bear", role="argue against", client=Script(say("sell")))
    coord = Script(
        call("delegate_to_bull", {"task": "case for"}, "a"),
        call("delegate_to_bear", {"task": "case against"}, "b"),
        say("balanced: hold"),
    )
    team = Team([bull, bear], "m", client=coord, instructions="be fair")
    run = team.run("invest?")
    assert run.content == "balanced: hold"
    assert [c.result for c in run.tool_calls] == ["buy", "sell"]
    assert len(team.member_runs) == 2
    system = coord.requests[0]["messages"][0]["content"]
    assert "Bull: argue for" in system and "be fair" in system
    assert "Team('team'" in repr(team)


def test_team_denied_delegation_and_stopped_member(capsys: pytest.CaptureFixture[str]) -> None:
    gate = Gate([deny_tools(["delegate_to_bear"])], mode="enforce")
    stuck = Agent("m", name="Bull", client=Script(say("x")), max_steps=1, output_schema=Report)
    bear = Agent("m", name="Bear", client=Script(say("y")))
    coord = Script(call("delegate_to_bull", {"task": "t"}), say("done"))
    team = Team([stuck, bear], "m", client=coord, gate=gate)
    run = team.print_response("go")
    assert run.tool_calls[0].result.startswith("[Bull stopped:")
    coord.replies = [call("delegate_to_bear", {"task": "t"})]
    assert team.run("go").tool_calls[0].blocked
    with pytest.raises(ValueError, match="at least one"):
        Team([], "m", client=coord)
    with pytest.raises(ValueError, match="distinct"):
        Team([bear, Agent("m", name="bear", client=coord)], "m", client=coord)


def _kill_switch_team(member_gate: str) -> tuple[Team, Gate, list[str]]:
    """A team whose member engages the team gate's kill-switch, then calls a tool again.

    ``member_gate`` is "shared" (the team's gate), "own" (a separate gate) or "default"
    (no gate anywhere: team and member both use the process default gate).
    """
    if member_gate == "default":
        set_default_gate(Gate(mode="enforce"))
    team_gate = default_gate() if member_gate == "default" else Gate(mode="enforce")
    ran: list[str] = []

    def halt() -> str:
        """Engage the team gate's kill-switch."""
        ran.append("halt")
        team_gate.engage_kill_switch("operator stop")
        return "halted"

    def ping() -> str:
        """Reply pong."""
        ran.append("ping")
        return "pong"

    member = Agent(
        "m",
        name="w",
        tools=[halt, ping],
        gate={"shared": team_gate, "own": Gate(mode="enforce")}.get(member_gate),
        client=Script(call("halt", {}, "h"), call("ping", {}, "p"), say("done")),
    )
    coord = Script(call("delegate_to_w", {"task": "t"}), say("fin"))
    gate = None if member_gate == "default" else team_gate
    return Team([member], "m", client=coord, gate=gate), team_gate, ran


def test_team_kill_switch_reaches_members_whatever_gate_they_use() -> None:
    # The member checks the team's gate: the kill-switch stops its next tool call.
    team, _, ran = _kill_switch_team("shared")
    team.run("go")
    assert ran == ["halt"]

    # The member has a gate of its own: the team's kill-switch still stops its tool calls.
    team, team_gate, ran = _kill_switch_team("own")
    team.run("go")
    assert ran == ["halt"]
    assert not team_gate.decide(Action("delegate_to_w", agent="team")).allowed

    # No gate anywhere: both use the process default gate, so the kill-switch reaches it.
    team, _, ran = _kill_switch_team("default")
    team.run("go")
    assert ran == ["halt"]


def test_team_continue_run() -> None:
    worker = Agent("m", name="w", client=Script(say("ok")))
    coord = Script(call("delegate_to_w", {"task": "t"}), say("fin"))
    team = Team([worker], "m", client=coord, gate=Gate([require_approval(["delegate_to_w"])]))
    team.coordinator.gate.mode = team.coordinator.gate.mode.parse("enforce")
    paused = team.run("go")
    assert paused.status == "paused"
    assert team.continue_run(paused).content == "fin"


# -- workflow ----------------------------------------------------------------------------


def test_workflow_runs_steps_in_order(capsys: pytest.CaptureFixture[str]) -> None:
    research = Agent("m", client=Script(say(" raw data ")))
    writer_client = Script(say("brief"))
    writer = Agent("m", client=writer_client)
    wf = Workflow([Step("Research", agent=research), Step("Clean", function=str.strip),
                   Step("Write", agent=writer)], name="w")  # fmt: skip
    out = wf.print_response("analyze")
    assert out.status == "completed" and out.content == "brief"
    assert [s.name for s in out.steps] == ["Research", "Clean", "Write"]
    assert writer_client.requests[0]["messages"][-1]["content"] == "raw data"
    assert "== Clean (completed)" in capsys.readouterr().out
    assert "Workflow('w'" in repr(wf)


def test_workflow_stops_at_a_step_that_does_not_complete(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gate = Gate([deny_tools(["delete_file"])], mode="enforce")
    blocked = Agent(
        "m", [delete_file], gate=gate, client=Script(call("delete_file", {"path": "p"}))
    )
    team = Team([Agent("m", name="x", client=Script(say("a")))], "m", client=Script(say("t")))
    after = Agent("m", client=Script())
    wf = Workflow([Step("Team", team=team), Step("Act", agent=blocked), Step("After", agent=after)])
    out = wf.print_response("go")
    assert out.status == "stopped" and out.stopped_at == "Act" and out.content is None
    assert "[stopped: safe_state]" in capsys.readouterr().out
    with pytest.raises(ValueError, match="exactly one"):
        Step("bad")
    with pytest.raises(ValueError, match="at least one"):
        Workflow([])
    with pytest.raises(ValueError, match="distinct"):
        Workflow([Step("a", function=str), Step("a", function=str)])


# -- delegated scope ---------------------------------------------------------------------


def _wire_team(
    *,
    scopes: Mapping[str, Scope] | None = None,
    scope: Scope | None = None,
    team_mode: str = "shadow",
    member_mode: str = "enforce",
    calibrate: bool = True,
) -> tuple[Team, Gate, Gate, list[str], list[Decision]]:
    """A team in ``team_mode`` and a member ``m`` with its own gate and a calibrated monitor.

    The member's baseline has seen ``wire_transfer`` as normal traffic, so only the scope
    can object to it.
    """
    ran: list[str] = []

    def wire_transfer(amount: int) -> str:
        """Move money."""
        ran.append("wire_transfer")
        return "sent"

    monitor = Monitor(Budget(baseline_n=20))
    if calibrate:
        for _ in range(20):
            monitor.record(
                Action("wire_transfer", {"amount": 10}, agent="m"), latency_ms=1.0, error=False
            )
    member_gate = Gate(mode=member_mode, monitor=monitor)
    seen: list[Decision] = []
    member_gate.subscribe(seen.append)
    member = Agent(
        "m",
        [wire_transfer],
        name="m",
        gate=member_gate,
        client=Script(call("wire_transfer", {"amount": 10}, "w"), say("done")),
    )
    coord = Script(call("delegate_to_m", {"task": "pay"}, "d"), say("fin"))
    team_gate = Gate(mode=team_mode)
    team = Team([member], "m", client=coord, gate=team_gate, scope=scope, scopes=scopes)
    return team, team_gate, member_gate, ran, seen


@pytest.mark.parametrize("use_arun", [False, True])
def test_scope_blocks_a_member_with_its_own_enforcing_gate_under_a_shadow_team(
    use_arun: bool,
) -> None:
    def run(team: Team) -> Any:
        return asyncio.run(team.arun("go")) if use_arun else team.run("go")

    # without a scope the calibrated member is allowed to wire money
    team, _, _, ran, seen = _wire_team()
    run(team)
    assert ran == ["wire_transfer"] and seen[0].allowed and not seen[0].findings

    team, _, member_gate, ran, seen = _wire_team(scopes={"m": Scope(tools=frozenset({"read"}))})
    out = run(team)
    assert out.content == "fin"  # the coordinator, in shadow, still delegates
    assert ran == []  # the tool did not run
    (decision,) = seen
    assert not decision.allowed and decision.verdict is Level.BLOCK and decision.enforced
    assert [f.axiom for f in decision.findings] == ["scope"]
    assert team.member_runs[0].tool_calls[0].blocked
    assert member_gate.safe_state("m") is not None


def test_scope_for_the_team_applies_to_members_and_never_to_the_coordinator() -> None:
    team, team_gate, _, ran, seen = _wire_team(scope=Scope(deny=frozenset({"wire_transfer"})))
    decisions: list[Decision] = []
    team_gate.subscribe(decisions.append)
    team.run("go")
    assert ran == [] and not seen[0].allowed
    assert [d.action.tool for d in decisions] == ["delegate_to_m"] and decisions[0].allowed
    assert not decisions[0].findings


def test_member_scopes_are_narrowed_with_the_team_ceiling() -> None:
    a = Agent("m", name="Alpha One", client=Script(say("a")))
    b = Agent("m", name="Beta", client=Script(say("b")))
    team = Team(
        [a, b],
        "m",
        client=Script(),
        scope=Scope(tools=frozenset({"read", "write"}), max_calls=5),
        scopes={"alpha_one": Scope(tools=frozenset({"write", "pay"}), max_calls=2)},
    )
    assert team._scopes["alpha_one"].tools == frozenset({"write"})
    assert team._scopes["alpha_one"].max_calls == 2
    assert team._scopes["beta"] == Scope(tools=frozenset({"read", "write"}), max_calls=5)
    with pytest.raises(ValueError, match="not members: ghost"):
        Team([a], "m", client=Script(), scopes={"ghost": Scope()})
    assert Team([a], "m", client=Script())._scopes == {}


def test_the_team_modes_reach_the_member_only_when_there_is_a_scope() -> None:
    # a scope with room to spare: the team gate's enforce mode now applies to the member
    team, _, _, ran, seen = _wire_team(
        scope=Scope(deny=frozenset({"other"})), team_mode="enforce", member_mode="shadow"
    )
    team.run("go")
    assert seen[0].mode is Mode.ENFORCE and ran == ["wire_transfer"]  # allowed, but enforcing

    team, _, _, ran, seen = _wire_team(
        scope=Scope(deny=frozenset({"wire_transfer"})), team_mode="enforce", member_mode="shadow"
    )
    team.run("go")
    assert not seen[0].allowed and ran == []

    # no scope: the member keeps its own mode, so a shadow gate lets the call through
    team, _, _, ran, seen = _wire_team(team_mode="enforce", member_mode="shadow", calibrate=False)
    team.run("go")
    assert seen[0].mode is Mode.SHADOW and ran == ["wire_transfer"]


def test_the_team_kill_switch_stops_a_member_whose_own_gate_is_in_shadow() -> None:
    team_gate = Gate(mode="shadow")
    own = Gate(mode="shadow")
    seen: list[Decision] = []
    own.subscribe(seen.append)
    ran: list[str] = []

    def halt() -> str:
        """Engage the team gate's kill-switch."""
        team_gate.engage_kill_switch("operator stop")
        return "halted"

    def ping() -> str:
        """Reply pong."""
        ran.append("ping")
        return "pong"

    member = Agent(
        "m",
        [halt, ping],
        name="w",
        gate=own,
        client=Script(call("halt", {}, "h"), call("ping", {}, "p"), say("done")),
    )
    coord = Script(call("delegate_to_w", {"task": "t"}), say("fin"))
    Team([member], "m", client=coord, gate=team_gate).run("go")
    assert ran == []
    assert seen[-1].enforced and not seen[-1].allowed
    assert [f.axiom for f in seen[-1].findings] == ["kill-switch"]


def _capture(team: Team, *gates: Gate) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for gate in gates:
        gate.subscribe(
            lambda d: records.append(
                {
                    k: v
                    for k, v in d.to_record().items()
                    if k not in {"decision_id", "action_id", "decided_ns", "decided_at"}
                }
            )
        )
    team.run("go")
    return records


def test_a_team_without_a_scope_records_exactly_what_it_did_before() -> None:
    plain, plain_team_gate, plain_member_gate, _, _ = _wire_team()
    empty, empty_team_gate, empty_member_gate, _, _ = _wire_team(scope=Scope())
    before = _capture(plain, plain_team_gate, plain_member_gate)
    after = _capture(empty, empty_team_gate, empty_member_gate)
    assert before == after  # an empty ceiling changes nothing either
    assert [(r["agent"], r["tool"], r["verdict"], r["mode"], r["allowed"]) for r in before] == [
        ("team", "delegate_to_m", "GO", "shadow", True),
        ("m", "wire_transfer", "GO", "enforce", True),
    ]
    assert all(r["findings"] == [] and not r["safe_state"] for r in before)


def test_approving_a_delegation_does_not_approve_what_the_member_does() -> None:
    ran: list[str] = []

    def pay() -> str:
        """Pay."""
        ran.append("pay")
        return "paid"

    member = Agent(
        "m",
        [pay],
        name="w",
        gate=Gate([require_approval(["pay"])], mode="enforce"),
        client=Script(call("pay", {}, "p"), say("done")),
    )
    team_gate = Gate([require_approval(["delegate_to_w"])], mode="enforce")
    team = Team(
        [member],
        "m",
        client=Script(call("delegate_to_w", {"task": "t"}, "d"), say("fin")),
        gate=team_gate,
        scope=Scope(max_calls=10),
    )
    paused = team.run("go")
    assert paused.status == "paused"
    team.continue_run(paused)  # the human approves the delegation
    assert ran == []  # the member's own LIMIT was not lifted by it
    assert team.member_runs[0].status == "paused"


def test_a_member_in_two_teams_is_only_limited_in_the_team_that_limits_it() -> None:
    ran: list[str] = []

    def wire_transfer(amount: int) -> str:
        """Move money."""
        ran.append("wire_transfer")
        return "sent"

    gate = Gate(mode="enforce")
    seen: list[Decision] = []
    gate.subscribe(seen.append)
    wire = call("wire_transfer", {"amount": 1}, "w")
    member = Agent(
        "m", [wire_transfer], name="m", gate=gate, client=Script(wire, say("a"), wire, say("b"))
    )

    def coordinator() -> Script:
        return Script(call("delegate_to_m", {"task": "x"}, "d"), say("fin"))

    free = Team([member], "m", client=coordinator())
    limited = Team([member], "m", client=coordinator(), scopes={"m": Scope(tools=frozenset())})
    free.run("go")
    assert ran == ["wire_transfer"] and seen[-1].allowed
    assert current_envelope() is None
    limited.run("go")
    assert ran == ["wire_transfer"] and not seen[-1].allowed
    assert [f.axiom for f in seen[-1].findings] == ["scope"]


def test_a_team_inside_a_delegated_block_counts_one_level_deeper() -> None:
    team, _, _, ran, seen = _wire_team(scope=Scope())
    with delegated(Scope(max_depth=1), agent="outer"):
        team.run("go")  # the member runs at depth 2
    assert ran == [] and [f.axiom for f in seen[0].findings] == ["scope-depth"]


def test_workflow_steps_see_a_scope_only_through_a_team_or_an_enclosing_block() -> None:
    def pay() -> str:
        """Pay."""
        return "paid"

    def step_agent() -> Agent:
        return Agent(
            "m", [pay], gate=Gate(mode="enforce"), client=Script(call("pay", {}, "p"), say("ok"))
        )

    # an agent step has no envelope of its own: a team's scope does not leak into it
    team, *_ = _wire_team(scopes={"m": Scope(deny=frozenset({"pay"}))})
    agent = step_agent()
    out = Workflow([Step("T", team=team), Step("A", agent=agent)]).run("go")
    assert out.status == "completed" and out.steps[1].run.tool_calls[0].result == "paid"  # type: ignore[union-attr]
    # a block opened around the workflow covers the steps that run inside it
    agent = step_agent()
    with delegated(Scope(deny=frozenset({"pay"})), agent="outer"):
        out = Workflow([Step("A", agent=agent)]).run("go")
    assert out.steps[0].run.tool_calls[0].blocked  # type: ignore[union-attr]


def _reader_team(**team_options: Any) -> tuple[Team, list[Decision]]:
    def read(path: str) -> str:
        """Read."""
        return path

    gate = Gate(mode="enforce")
    seen: list[Decision] = []
    gate.subscribe(seen.append)
    member = Agent(
        "m",
        [read],
        name="m",
        gate=gate,
        client=Script(
            call("read", {"path": "a"}, "r1"),
            say("one"),
            call("read", {"path": "b"}, "r2"),
            say("two"),
        ),
    )
    coord = Script(
        call("delegate_to_m", {"task": "x"}, "d1"),
        call("delegate_to_m", {"task": "y"}, "d2"),
        say("fin"),
    )
    return Team([member], "m", client=coord, **team_options), seen


def test_max_calls_of_a_team_counts_across_delegations() -> None:
    team, seen = _reader_team(scope=Scope(max_calls=1))
    team.run("go")
    assert [d.allowed for d in seen] == [True, False]
    assert [f.axiom for f in seen[1].findings] == ["scope-calls"]


def test_two_scopes_keys_for_one_member_are_refused() -> None:
    member = Agent("m", name="Alpha One", client=Script())
    with pytest.raises(ValueError, match="two entries"):
        Team([member], "m", client=Script(), scopes={"alpha_one": Scope(), "Alpha-One": Scope()})


def test_a_paused_member_resumed_inside_delegated_stays_in_scope() -> None:
    ran: list[str] = []

    def pay() -> str:
        """Pay."""
        ran.append("pay")
        return "paid"

    def paused_member() -> tuple[Agent, Any]:
        member = Agent(
            "m",
            [pay],
            name="w",
            gate=Gate([require_approval(["pay"])], mode="enforce"),
            client=Script(call("pay", {}, "p"), say("done")),
        )
        return member, member.run("go")

    scope = Scope(deny=frozenset({"pay"}))
    member, paused = paused_member()
    assert paused.status == "paused"
    member.continue_run(paused)  # resumed on its own: the scope is gone
    assert ran == ["pay"]

    ran.clear()
    member, paused = paused_member()
    with delegated(scope, agent="w", gate=member.gate):  # the documented workaround
        member.continue_run(paused)
    assert ran == []
