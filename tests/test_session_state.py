"""Tests for session state: injection into tools, persistence, audit and workflows."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from aeon.adapters import ToolBox
from aeon.adapters.openai import tool_specs
from aeon.agents import Agent, Model, SqliteDb, Step, Workflow
from aeon.axioms import Gate
from aeon.axioms.builtin import require_approval
from tests.test_agent_sdk import Script, Sink, call, say


def add_item(item: str, session_state: dict[str, Any]) -> str:
    """Add an item to the shopping list."""
    session_state.setdefault("items", []).append(item)
    return f"added {item}"


def count(session_state: dict[str, Any]) -> int:
    """How many items are on the list."""
    return len(session_state.get("items", []))


def plain(path: str, **kwargs: Any) -> str:
    """A tool that does not take session state."""
    return f"{path} {sorted(kwargs)}"


def agent(client: Any, **kw: Any) -> Agent:
    kw.setdefault("gate", Gate(mode="enforce"))
    return Agent(Model("m", client, "openai"), tools=[add_item, count, plain], **kw)


def test_tools_get_the_state_and_the_model_does_not_see_it() -> None:
    a = agent(Script(call("add_item", {"item": "milk"}), say("ok")), session_state={"items": []})
    run = a.run("add milk")
    assert run.session_state == {"items": ["milk"]}
    assert a.session_state == {"items": []}  # the default is never mutated
    specs = {s["function"]["name"]: s["function"]["parameters"] for s in tool_specs(a.toolbox)}
    assert "session_state" not in specs["add_item"]["properties"]
    assert specs["add_item"]["required"] == ["item"]
    assert "session_state" not in specs["count"]["properties"]


def test_state_persists_per_session_with_precedence(tmp_path: Path) -> None:
    db = SqliteDb(tmp_path / "s.db")
    client = Script(call("add_item", {"item": "milk"}), say("ok"), say("ok"), say("ok"))
    a = agent(client, db=db, session_state={"items": [], "store": "default"})
    a.run("add milk", session_id="s1")
    assert db.get_session_state("s1") == ({"items": ["milk"], "store": "default"}, 1)
    run = a.run("again", session_id="s1", session_state={"store": "corner"})
    assert run.session_state == {"items": ["milk"], "store": "corner"}
    assert db.get_session_state("s1")[1] == 2
    other = a.run("new", session_id="s2")
    assert other.session_state == {"items": [], "store": "default"}
    assert '"sessions"' in db.export()
    assert db.clear_session_state("s1") and not db.clear_session_state("s1")


def test_state_in_context_is_a_delimited_data_block() -> None:
    client = Script(say("ok"))
    agent(client, session_state={"city": "Lisbon"}, add_session_state_to_context=True).run("hi")
    system = client.requests[0]["messages"][0]["content"]
    assert '<session_state>\n{"city": "Lisbon"}\n</session_state>' in system
    big = Script(say("ok"))
    agent(big, session_state={"x": "y" * 9000}, add_session_state_to_context=True).run("hi")
    assert "[truncated]" in big.requests[0]["messages"][0]["content"]


def test_a_model_sent_session_state_is_gated_then_refused() -> None:
    sink = Sink()
    client = Script(call("add_item", {"item": "x", "session_state": {"items": ["evil"]}}), say("k"))
    a = agent(client, gate=Gate(mode="enforce", audit=sink), session_state={"items": []})
    run = a.run("go")
    assert run.tool_calls[0].is_error and "filled in by the agent" in (
        run.tool_calls[0].result or ""
    )
    assert run.session_state == {"items": []}
    decisions = [d for k, d in sink.records if k == "decision"]
    assert decisions and "session_state" in json.dumps(decisions[0])
    kw = Script(call("plain", {"path": "p", "session_state": {}}), say("k"))
    assert agent(kw).run("go").tool_calls[0].is_error  # **kwargs does not let it through


def test_state_changes_are_audited_without_values() -> None:
    sink = Sink()
    client = Script(call("add_item", {"item": "secret-thing"}), call("count", {}, "c2"), say("ok"))
    agent(client, gate=Gate(mode="enforce", audit=sink)).run("go")
    changes = [d for k, d in sink.records if k == "session_state_change"]
    assert len(changes) == 1  # count() read the state without changing it
    assert changes[0]["tool"] == "add_item" and changes[0]["keys_changed"] == ["items"]
    assert changes[0]["before_sha256"] != changes[0]["after_sha256"]
    assert "secret-thing" not in json.dumps(changes)


def test_invalid_state_is_refused_before_the_run() -> None:
    with pytest.raises(ValueError, match="JSON"):
        Agent(Model("m", Script(), "openai"), session_state={"f": object()})
    a = agent(Script(say("ok")))
    with pytest.raises(ValueError, match="JSON"):
        a.run("go", session_state={"f": {1, 2}})


def test_unsaveable_state_is_recorded_not_raised(tmp_path: Path) -> None:
    def bad(session_state: dict[str, Any]) -> str:
        """Store something JSON cannot hold."""
        session_state["when"] = object()
        return "ok"

    sink = Sink()
    db = SqliteDb(tmp_path / "s.db")
    a = Agent(Model("m", Script(call("bad", {}), say("done")), "openai"), tools=[bad], db=db,
              gate=Gate(mode="enforce", audit=sink))  # fmt: skip
    run = a.run("go", session_id="s")
    assert run.status == "completed" and "session_state" in run.hook_errors[0]
    assert [k for k, _ in sink.records].count("session_state_error") == 1
    assert db.get_session_state("s") == ({}, 0)


def test_concurrent_save_is_a_conflict_not_an_overwrite(tmp_path: Path) -> None:
    sink = Sink()
    db = SqliteDb(tmp_path / "s.db")

    def sneak(session_state: dict[str, Any]) -> str:
        """Another run saves this session meanwhile."""
        db.set_session_state("s", {"other": True})
        session_state["mine"] = True
        return "ok"

    a = Agent(Model("m", Script(call("sneak", {}), say("done")), "openai"), tools=[sneak], db=db,
              gate=Gate(mode="enforce", audit=sink))  # fmt: skip
    run = a.run("go", session_id="s")
    assert run.session_state_conflict
    assert db.get_session_state("s") == ({"other": True}, 1)
    assert [k for k, _ in sink.records].count("session_state_conflict") == 1
    assert db.set_session_state("s", {}, version=0) is None


def test_paused_run_keeps_its_state_and_saves_once_resumed(tmp_path: Path) -> None:
    db = SqliteDb(tmp_path / "s.db")
    gate = Gate([require_approval(["add_item"])], mode="enforce")
    a = agent(Script(call("add_item", {"item": "milk"}), say("ok")), db=db, gate=gate)
    run = a.run("add milk", session_id="s")
    assert run.status == "paused" and db.get_session_state("s") == ({}, 0)
    run = a.continue_run(run, approve=True)
    assert run.session_state == {"items": ["milk"]}
    assert db.get_session_state("s") == ({"items": ["milk"]}, 1)


def test_arun_injects_state_into_sync_and_async_tools() -> None:
    async def async_add(item: str, session_state: dict[str, Any]) -> str:
        """Add an item, async."""
        session_state.setdefault("items", []).append(item)
        return "ok"

    client = Script(call("add_item", {"item": "a"}), call("async_add", {"item": "b"}, "c2"),
                    say("done"))  # fmt: skip
    a = Agent(Model("m", client, "openai"), tools=[add_item, async_add], gate=Gate())
    run = asyncio.run(a.arun("go"))
    assert run.session_state == {"items": ["a", "b"]}


def test_toolbox_injects_a_fresh_dict_without_an_agent() -> None:
    box = ToolBox(gate=Gate())
    box.add("count", count)
    assert box.call("count") == 0
    assert box.call("count", session_state={"items": [1, 2]}) == 2


def test_workflow_hands_the_state_from_step_to_step() -> None:
    first = agent(Script(call("add_item", {"item": "milk"}), say("one")), name="first")
    second = agent(Script(call("add_item", {"item": "eggs"}), say("two")), name="second")
    flow = Workflow([Step("a", agent=first), Step("b", agent=second)])
    out = flow.run("go", session_state={"items": []})
    assert out.session_state == {"items": ["milk", "eggs"]}
    lone = Workflow([Step("a", agent=agent(Script(say("x")), name="lone"))])
    assert lone.run("go").session_state is None  # no state given, none handed on
    first2 = agent(Script(call("add_item", {"item": "x"}), say("one")), name="first")
    flow2 = Workflow([Step("a", agent=first2), Step("f", function=str.upper)])
    out2 = asyncio.run(flow2.arun("go", session_state={}))
    assert out2.session_state == {"items": ["x"]} and out2.content == "ONE"
