"""Delegation chain in the decision records: origin, chain, boundary, events and trace."""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from aeon._util import digest
from aeon.adapters import ToolBox
from aeon.agents import Agent, Team
from aeon.audit import AuditLog, read, trace
from aeon.axioms import (
    Action,
    Decision,
    Gate,
    Hop,
    Origin,
    Scope,
    delegated,
    enforce,
    propagate,
)
from aeon.axioms._origin import MAX_CHAIN
from aeon.cli.main import main
from tests.test_agent_sdk import Script, call, say


def _records(gate: Gate) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    gate.subscribe(lambda d: out.append(d.to_record(include_origin=True)))
    return out


# -- root actions ----------------------------------------------------------------------------


def test_a_root_decision_is_its_own_chain() -> None:
    gate = Gate()
    d = gate.decide(Action("ls", agent="a"))
    rec = d.to_record(include_origin=True)
    assert rec["originator"] == "a" and rec["chain"] == [] and rec["depth"] == 0
    assert rec["parent_decision_id"] is None and rec["chain_id"] == d.id == d.chain_id
    assert rec["boundary"] == "local" and rec["principal"] is None and rec["remote"] is None
    assert rec["scope_sha256"] is None and "truncated" not in rec


def test_to_record_keeps_its_old_shape_by_default() -> None:
    rec = Gate().decide(Action("ls")).to_record()
    assert "chain" not in rec and "boundary" not in rec and "originator" not in rec


def test_the_audit_log_gets_the_origin_fields(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    with AuditLog(path) as log:
        Gate(audit=log).decide(Action("ls", agent="a"))
    (rec,) = [r for r in read(str(path)) if r["type"] == "decision"]
    assert (
        rec["data"]["originator"] == "a" and rec["data"]["chain_id"] == rec["data"]["decision_id"]
    )


def test_with_approval_keeps_boundary_and_origin() -> None:
    origin = Origin("root", (Hop("root", "d1", "delegate"),), chain_id="d1")
    a = Action("pay", agent="m", boundary="subagent", origin=origin)
    b = a.with_approval()
    assert b.approved and b.boundary == "subagent" and b.origin is origin and b.id == a.id


def test_unknown_boundary_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown boundary"):
        Action("x", boundary="wire")


def test_origin_depth_cannot_hide_hops() -> None:
    with pytest.raises(ValueError, match="depth"):
        Origin("a", (Hop("a", "d", "t"),), depth=0)


def test_an_origin_set_by_the_caller_is_kept() -> None:
    origin = Origin("svc", (Hop("svc", "p1", "call"),), chain_id="r1", principal="alice")
    d = Gate().decide(Action("ls", agent="a", origin=origin))
    rec = d.to_record(include_origin=True)
    assert d.action.origin is origin
    assert rec["parent_decision_id"] == "p1" and rec["chain_id"] == "r1"
    assert rec["principal"] == "sha256:" + digest("alice")
    assert (
        Gate(include_principal=True)
        .decide(Action("ls", origin=origin))
        .to_record(include_origin=True, include_principal=True)["principal"]
        == "alice"
    )


def test_the_gate_records_the_principal_in_clear_only_when_asked(tmp_path: Path) -> None:
    path = tmp_path / "p.jsonl"
    origin = Origin("svc", principal="alice")
    with AuditLog(path) as log:
        Gate(audit=log).decide(Action("ls", origin=origin))
        Gate(audit=log, include_principal=True).decide(Action("ls", origin=origin))
    hidden, shown = [r["data"]["principal"] for r in read(str(path)) if r["type"] == "decision"]
    assert hidden.startswith("sha256:") and "alice" not in hidden and shown == "alice"


# -- nesting through enforce -----------------------------------------------------------------


def test_an_action_inside_a_running_one_points_to_its_decision() -> None:
    gate = Gate()
    seen: list[Decision] = []
    gate.subscribe(seen.append)

    @enforce(gate=gate, agent="inner")
    def leaf() -> str:
        return "ok"

    @enforce(gate=gate, agent="outer")
    def parent() -> str:
        return leaf()

    assert parent() == "ok"
    outer, inner = seen
    assert inner.action.origin is not None
    assert inner.action.origin.parent_decision_id == outer.id
    assert inner.chain_id == outer.id and inner.action.origin.originator == "outer"
    assert inner.action.origin.chain == (Hop("outer", outer.id, "parent"),)


def test_a_blocked_action_does_not_become_a_parent() -> None:
    from aeon.axioms import ActionBlocked
    from aeon.axioms.builtin import deny_tools

    gate = Gate([deny_tools(["parent"])], mode="enforce")
    with pytest.raises(ActionBlocked):
        enforce(lambda: None, gate=gate, tool="parent")()
    d = gate.decide(Action("next"))
    assert d.action.origin is None and d.chain_id == d.id


def test_two_gates_on_the_same_call_add_no_hop() -> None:
    outer_gate, inner_gate = Gate(), Gate()
    inner: list[Decision] = []
    outer: list[Decision] = []
    inner_gate.subscribe(inner.append)
    outer_gate.subscribe(outer.append)

    @enforce(gate=inner_gate, agent="a")
    def read_file(path: str) -> str:
        return path

    box = ToolBox(gate=outer_gate, agent="a")
    box.add("read_file", read_file)
    assert box.call("read_file", {"path": "x"}) == "x"
    (d,) = inner
    assert d.action.origin is not None and d.action.origin.chain == ()
    assert d.chain_id == outer[0].id  # tied to the outer decision, not a new root


def test_the_chain_keeps_the_last_hops_and_counts_them_all() -> None:
    gate = Gate()
    seen: list[Decision] = []
    gate.subscribe(seen.append)

    def nest(level: int) -> None:
        if level == MAX_CHAIN + 3:
            return
        enforce(lambda: nest(level + 1), gate=gate, agent=f"a{level}", tool=f"t{level}")()

    nest(0)
    last = seen[-1]
    origin = last.action.origin
    assert origin is not None and origin.depth == MAX_CHAIN + 2
    assert len(origin.chain) == MAX_CHAIN and origin.truncated
    assert origin.chain[-1].decision_id == seen[-2].id and origin.chain_id == seen[0].id
    assert last.to_record(include_origin=True)["truncated"] is True


def test_async_executor_marks_the_running_action() -> None:
    gate = Gate()
    seen: list[Decision] = []
    gate.subscribe(seen.append)

    @enforce(gate=gate, agent="leaf")
    async def leaf() -> int:
        await asyncio.sleep(0)
        return 1

    @enforce(gate=gate, agent="root")
    async def root() -> int:
        return await leaf() + await asyncio.to_thread(lambda: 1)

    assert asyncio.run(root()) == 2
    assert seen[1].action.origin is not None
    assert seen[1].action.origin.parent_decision_id == seen[0].id


def test_threads_lose_the_chain_unless_propagated() -> None:
    gate = Gate()
    seen: list[Decision] = []
    gate.subscribe(seen.append)
    leaf = enforce(lambda: "x", gate=gate, agent="worker", tool="leaf")

    def fan_out() -> None:
        with ThreadPoolExecutor(1) as pool:
            pool.submit(leaf).result()
            pool.submit(propagate(leaf)).result()
        t = threading.Thread(target=propagate(leaf))
        t.start()
        t.join()

    enforce(fan_out, gate=gate, agent="boss")()
    root, lost, kept, threaded = seen
    assert lost.action.origin is None and lost.chain_id == lost.id
    for d in (kept, threaded):
        assert d.action.origin is not None and d.action.origin.parent_decision_id == root.id


def test_propagate_keeps_the_delegated_scope() -> None:
    gate = Gate(mode="enforce")
    seen: list[Decision] = []
    gate.subscribe(seen.append)
    with delegated(Scope(tools=frozenset({"ok"})), agent="m"), ThreadPoolExecutor(1) as pool:
        pool.submit(propagate(lambda: gate.decide(Action("rm", agent="m")))).result()
    assert not seen[0].allowed and seen[0].action.boundary == "subagent"
    assert seen[0].scope_sha256 is not None


def test_observe_records_the_decision_id(tmp_path: Path) -> None:
    path = tmp_path / "r.jsonl"
    with AuditLog(path) as log:
        gate = Gate(audit=log)
        enforce(lambda: 1, gate=gate, tool="t")()
    recs = list(read(str(path)))
    decision = next(r for r in recs if r["type"] == "decision")
    result = next(r for r in recs if r["type"] == "result")
    assert result["data"]["decision_id"] == decision["data"]["decision_id"]


# -- teams -----------------------------------------------------------------------------------


def _team(path: Path, scopes: dict[str, Scope] | None = None) -> tuple[Team, AuditLog]:
    log = AuditLog(path)
    team_gate = Gate(audit=log)

    def lookup(q: str) -> str:
        """Look something up."""
        return q

    def pay(amount: int) -> str:
        """Pay."""
        return "paid"

    member_gate = Gate(audit=log, mode="enforce")
    member = Agent(
        "m",
        [lookup, pay],
        name="m",
        gate=member_gate,
        client=Script(call("lookup", {"q": "x"}, "l"), call("pay", {"amount": 1}, "p"), say("ok")),
    )
    coord = Script(call("delegate_to_m", {"task": "go"}, "d"), say("fin"))
    return Team([member], "m", client=coord, gate=team_gate, scopes=scopes), log


def _decisions(path: Path) -> list[dict[str, Any]]:
    return [r for r in read(str(path)) if r["type"] == "decision"]


def test_a_team_records_the_chain_and_the_delegation_events(tmp_path: Path) -> None:
    path = tmp_path / "team.jsonl"
    team, log = _team(path, scopes={"m": Scope(tools=frozenset({"lookup"}))})
    team.run("go")
    log.close()
    recs = list(read(str(path)))
    delegate, lookup, pay = (r["data"] for r in recs if r["type"] == "decision")
    assert delegate["tool"] == "delegate_to_m" and delegate["boundary"] == "local"
    for member in (lookup, pay):
        assert member["boundary"] == "subagent" and member["originator"] == "team"
        assert member["parent_decision_id"] == delegate["decision_id"]
        assert member["chain_id"] == delegate["decision_id"] and member["depth"] == 1
        assert member["chain"] == [
            {"agent": "team", "decision_id": delegate["decision_id"], "tool": "delegate_to_m"}
        ]
        assert member["scope_sha256"] == digest([Scope(tools=frozenset({"lookup"})).to_dict()])
    assert lookup["allowed"] and not pay["allowed"]
    events = [r["data"] for r in recs if r["type"].startswith("delegation.")]
    kinds = [r["type"] for r in recs if r["type"].startswith("delegation.")]
    assert kinds == ["delegation.start", "delegation.end"]
    assert all(e["parent_decision_id"] == delegate["decision_id"] for e in events)
    assert events[0]["agent"] == "m" and events[0]["by"] == "team" and events[1]["status"]


def test_a_team_under_arun_records_the_same_chain(tmp_path: Path) -> None:
    path = tmp_path / "ateam.jsonl"
    team, log = _team(path)
    asyncio.run(team.arun("go"))
    log.close()
    delegate, *members = (r["data"] for r in _decisions(path))
    assert members and all(m["parent_decision_id"] == delegate["decision_id"] for m in members)
    assert all(m["boundary"] == "subagent" for m in members)


def test_a_failing_member_still_closes_the_delegation(tmp_path: Path) -> None:
    path = tmp_path / "fail.jsonl"
    team, log = _team(path)
    member = team.members["m"]

    def boom(task: str) -> Any:
        raise RuntimeError("down")

    member.run = boom  # type: ignore[method-assign]
    team.run("go")
    log.close()
    kinds = [(r["type"], r["data"].get("status")) for r in read(str(path))]
    assert ("delegation.end", "error") in kinds


def test_two_levels_of_delegation_trace_back_to_the_root(tmp_path: Path) -> None:
    path = tmp_path / "deep.jsonl"
    log = AuditLog(path)
    gate = Gate(audit=log)
    inner_box = ToolBox(gate=gate, agent="clerk")
    inner_box.add("stamp", lambda: "stamped")

    def file_it(doc: str) -> str:
        """File a document."""
        return str(inner_box.call("stamp"))

    member = Agent(
        "m",
        [file_it],
        name="m",
        gate=gate,
        client=Script(call("file_it", {"doc": "x"}, "f"), say("ok")),
    )
    team = Team(
        [member],
        "m",
        client=Script(call("delegate_to_m", {"task": "t"}, "d"), say("y")),
        gate=gate,
        name="boss",
    )
    team.run("go")
    log.close()
    recs = _decisions(path)
    root, mid, leaf = (r["data"] for r in recs)
    assert leaf["depth"] == 2 and leaf["originator"] == "boss"
    assert [h["decision_id"] for h in leaf["chain"]] == [root["decision_id"], mid["decision_id"]]

    path_ = trace(read(str(path)), leaf["decision_id"])
    assert path_ is not None and path_["complete"] and path_["missing"] == []
    assert [s["tool"] for s in path_["steps"]] == ["delegate_to_m", "file_it", "stamp"]
    assert path_["chain_id"] == root["decision_id"]
    assert trace(read(str(path)), leaf["action_id"]) == path_
    assert trace(read(str(path)), "nope") is None


def test_trace_falls_back_to_the_hops_when_a_link_is_missing(tmp_path: Path) -> None:
    path = tmp_path / "deep.jsonl"
    with AuditLog(path) as log:
        gate = Gate(audit=log)
        leaf = enforce(lambda: 1, gate=gate, agent="c", tool="stamp")
        mid = enforce(lambda: leaf(), gate=gate, agent="b", tool="file_it")
        enforce(lambda: mid(), gate=gate, agent="a", tool="delegate")()
    recs = list(read(str(path)))
    _, middle, last = (r["data"] for r in recs if r["type"] == "decision")
    kept = [r for r in recs if r.get("data", {}).get("decision_id") != middle["decision_id"]]
    found = trace(kept, last["decision_id"])
    assert found is not None and not found["complete"]
    assert found["missing"] == [middle["decision_id"]]
    assert [(s["tool"], s["in_log"]) for s in found["steps"]] == [
        ("delegate", True),
        ("file_it", False),
        ("stamp", True),
    ]


def test_trace_treats_old_records_as_roots() -> None:
    old = {"type": "decision", "seq": 1, "data": {"decision_id": "d", "agent": "a", "tool": "t"}}
    found = trace([old, {"type": "result", "data": {}}], "d")
    assert found is not None and found["complete"] and found["chain_id"] == "d"
    assert found["steps"][0]["boundary"] == "local"


# -- CLI -------------------------------------------------------------------------------------


def test_cli_audit_chain(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "cli.jsonl"
    with AuditLog(path) as log:
        gate = Gate(audit=log)
        leaf = enforce(lambda: 1, gate=gate, agent="m", tool="stamp")
        enforce(lambda: leaf(), gate=gate, agent="boss", tool="delegate_to_m")()
    leaf_id = _decisions(path)[-1]["data"]["decision_id"]

    assert main(["audit", "chain", leaf_id, "--file", str(path)]) == 0
    text = capsys.readouterr().out
    assert "2 step(s), complete" in text and "boss/delegate_to_m" in text and "m/stamp" in text

    assert main(["audit", "chain", leaf_id, "--file", str(path), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [s["agent"] for s in data["steps"]] == ["boss", "m"]

    assert main(["audit", "chain", "missing-id", "--file", str(path)]) != 0
    assert "no decision" in capsys.readouterr().err


def test_cli_audit_chain_warns_about_a_missing_link(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "gap.jsonl"
    origin = Origin("svc", (Hop("svc", "elsewhere", "call"),), chain_id="elsewhere")
    with AuditLog(path) as log:
        d = Gate(audit=log).decide(Action("ls", agent="a", origin=origin))
    assert main(["audit", "chain", d.id, "--file", str(path)]) == 0
    text = capsys.readouterr().out
    assert (
        "incomplete" in text and "not in this log" in text and "warning: decision elsewhere" in text
    )


def test_a_double_wrapped_root_call_keeps_one_chain() -> None:
    gate = Gate()
    seen: list[Decision] = []
    gate.subscribe(seen.append)
    child = enforce(lambda: "c", gate=gate, agent="a", tool="child")

    @enforce(gate=gate, agent="a")
    def search() -> str:
        return str(child())

    box = ToolBox(gate=gate, agent="a")
    box.add("search", search)
    assert box.call("search") == "c"
    outer, inner, leaf = seen
    assert outer.chain_id == inner.chain_id == leaf.chain_id == outer.id
    assert leaf.action.origin is not None and leaf.action.origin.depth == 1


def test_a_root_action_is_not_copied() -> None:
    action = Action("ls")
    assert Gate().decide(action).action is action
