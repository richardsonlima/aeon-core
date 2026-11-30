"""Tests for the async agent API: arun, acontinue_run, async clients, tools and hooks."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from aeon.adapters import ToolBox
from aeon.agents import Agent, Model, ProviderError, RunEvent, SqliteDb, Step, Team, Workflow
from aeon.axioms import ActionBlocked, Gate
from aeon.axioms.builtin import deny_tools, require_approval
from tests.test_agent_sdk import Down, Script, Sink, call, delete_file, read_file, say


class AsyncScript(Script):
    """A Chat Completions client whose ``create`` is a coroutine function."""

    async def create(self, **kw: Any) -> Any:  # type: ignore[override]
        await asyncio.sleep(0)
        return super().create(**kw)


class WrappedAsync(Script):
    """Like the official SDKs: a sync-looking ``create`` that returns a coroutine."""

    def create(self, **kw: Any) -> Any:
        parent = super().create

        async def reply() -> Any:
            return parent(**kw)

        return reply()


async def lookup(city: str) -> str:
    """Look up a city."""
    await asyncio.sleep(0)
    return f"{city}: sunny"


def agent(client: Any, **kw: Any) -> Agent:
    kw.setdefault("gate", Gate(mode="enforce"))
    return Agent(Model("m", client, "openai"), **kw)


@pytest.mark.parametrize("client_type", [Script, AsyncScript, WrappedAsync])
def test_arun_with_sync_and_async_clients(client_type: type[Script]) -> None:
    client = client_type(call("read_file", {"path": "a"}), say("done"))
    run = asyncio.run(agent(client, tools=[read_file]).arun("read a"))
    assert run.status == "completed" and run.content == "done"
    assert run.tool_calls[0].result == "contents of a"


def test_arun_awaits_async_tools_through_the_gate() -> None:
    sink = Sink()
    client = Script(call("lookup", {"city": "Lisbon"}), say("ok"))
    a = agent(client, tools=[lookup], gate=Gate(mode="enforce", audit=sink))
    run = asyncio.run(a.arun("weather?"))
    assert run.tool_calls[0].result == "Lisbon: sunny"
    assert [k for k, _ in sink.records].count("decision") == 1


def test_sync_run_finishes_an_async_tool() -> None:
    client = Script(call("lookup", {"city": "Porto"}), say("ok"))
    run = agent(client, tools=[lookup]).run("weather?")
    assert run.tool_calls[0].result == "Porto: sunny"


def test_arun_stream_yields_the_same_events() -> None:
    client = Script(call("read_file", {"path": "a"}), say("done"))
    a = agent(client, tools=[read_file])

    async def collect() -> list[Any]:
        return [ev async for ev in a.arun("read a", stream=True)]

    events = asyncio.run(collect())
    kinds = [e.event for e in events]
    assert kinds[0] is RunEvent.run_started and kinds[-1] is RunEvent.run_completed
    assert RunEvent.tool_call_completed in kinds and events[-1].run is not None


def test_arun_blocked_call_and_safe_state() -> None:
    client = Script(call("delete_file", {"path": "x"}), say("never"))
    a = agent(client, tools=[delete_file], gate=Gate([deny_tools(["delete_file"])], mode="enforce"))
    run = asyncio.run(a.arun("delete x"))
    assert run.blocked and run.stop_reason == "safe_state"


def test_acontinue_run_and_async_approval_function() -> None:
    gate = Gate([require_approval(["delete_file"])], mode="enforce")
    a = agent(Script(call("delete_file", {"path": "x"}), say("done")), tools=[delete_file],
              gate=gate)  # fmt: skip
    paused = asyncio.run(a.arun("delete x"))
    assert paused.status == "paused"
    done = asyncio.run(a.acontinue_run(paused, approve=True))
    assert done.status == "completed" and done.tool_calls[0].result == "deleted x"
    assert gate.approver is None

    async def yes(c: Any) -> bool:
        return True

    inline = agent(Script(call("delete_file", {"path": "y"}), say("done")), tools=[delete_file],
                   gate=gate, approval=yes)  # fmt: skip
    assert asyncio.run(inline.arun("delete y")).tool_calls[0].result == "deleted y"


def test_an_approval_does_not_leak_to_a_concurrent_run() -> None:
    gate = Gate([require_approval(["delete_file"])], mode="enforce")

    async def slow_yes(c: Any) -> bool:
        await asyncio.sleep(0.01)
        return True

    approved = agent(Script(call("delete_file", {"path": "a"}), say("done")), tools=[delete_file],
                     gate=gate, approval=slow_yes, name="one")  # fmt: skip
    other = agent(Script(call("delete_file", {"path": "b"}), say("never")), tools=[delete_file],
                  gate=gate, name="two")  # fmt: skip

    async def both() -> tuple[Any, Any]:
        return await asyncio.gather(approved.arun("delete a"), other.arun("delete b"))

    first, second = asyncio.run(both())
    assert first.status == "completed" and first.tool_calls[0].result == "deleted a"
    assert second.status == "paused"  # its LIMIT was not lifted by the other run's yes


def test_approved_tool_call_is_recorded_and_block_still_blocks() -> None:
    sink = Sink()
    rules = [require_approval(["delete_file"]), deny_tools(["read_file"], unless_approved=False)]
    gate = Gate(rules, mode="enforce", audit=sink)
    box = ToolBox(gate=gate, agent="a")
    box.add("delete_file", delete_file)
    box.add("read_file", read_file)
    assert box.call("delete_file", {"path": "x"}, approved=True) == "deleted x"
    decision = [d for k, d in sink.records if k == "decision"][-1]
    assert decision["approved"] is True
    with pytest.raises(ActionBlocked):
        box.call("read_file", {"path": "x"}, approved=True)


def test_async_hooks_run_under_arun_and_run() -> None:
    seen: list[str] = []

    async def pre(run: Any) -> None:
        seen.append("pre")

    async def post(run: Any) -> None:
        seen.append("post")

    a = agent(Script(say("a"), say("b")), pre_hooks=[pre], post_hooks=[post])
    asyncio.run(a.arun("x"))
    a.run("y")
    assert seen == ["pre", "post", "pre", "post"]


def test_async_hook_in_sync_run_inside_a_loop_is_an_error() -> None:
    async def pre(run: Any) -> None:
        return None

    a = agent(Script(say("a")), pre_hooks=[pre])

    async def inside() -> None:
        a.run("x")

    with pytest.raises(RuntimeError, match="arun"):
        asyncio.run(inside())


def test_arun_fallback_and_all_fail() -> None:
    a = agent(Down(), fallback_models=[Model("b", AsyncScript(say("ok")), "openai")])
    run = asyncio.run(a.arun("go"))
    assert run.content == "ok" and run.model == "b" and len(run.fallbacks) == 1
    failing = agent(Down(), fallback_models=[Model("b", Down(), "openai")])
    with pytest.raises(ProviderError):
        asyncio.run(failing.arun("go"))


def test_arun_stops_on_the_kill_switch() -> None:
    gate = Gate(mode="enforce")
    gate.engage_kill_switch("operator")
    run = asyncio.run(agent(Script(), gate=gate).arun("go"))
    assert run.stop_reason == "kill_switch"


def test_concurrent_runs_save_memory_for_their_own_user(tmp_path: Any) -> None:
    db = SqliteDb(tmp_path / "m.db")

    def client_for(fact: str) -> Script:
        return Script(call("update_user_memory", {"memory": fact}), say("noted"))

    a = agent(client_for("likes tea"), db=db, enable_agentic_memory=True)
    b = agent(client_for("likes coffee"), db=db, enable_agentic_memory=True)

    async def both() -> None:
        await asyncio.gather(a.arun("hi", user_id="ana"), b.arun("hi", user_id="bo"))

    asyncio.run(both())
    assert db.get_memories("ana") == ["likes tea"]
    assert db.get_memories("bo") == ["likes coffee"]


def test_team_and_workflow_arun() -> None:
    member = agent(Script(say("member says hi")), name="helper", role="helps")
    coord = Script(call("delegate_to_helper", {"task": "greet"}), say("team done"))
    team = Team([member], Model("c", coord, "openai"), gate=Gate(mode="enforce"))
    run = asyncio.run(team.arun("greet"))
    assert run.content == "team done" and team.member_runs[0].content == "member says hi"

    async def shout(text: str) -> str:
        return text.upper()

    writer = agent(AsyncScript(say("draft")), name="writer")
    flow = Workflow([Step("write", agent=writer), Step("shout", function=shout)])
    out = asyncio.run(flow.arun("topic"))
    assert out.status == "completed" and out.content == "DRAFT"
    blocked = agent(Script(call("delete_file", {"path": "x"})), tools=[delete_file],
                    gate=Gate([deny_tools(["delete_file"])], mode="enforce"))  # fmt: skip
    stopped = asyncio.run(Workflow([Step("a", agent=blocked), Step("b", function=shout)]).arun("x"))
    assert stopped.status == "stopped" and stopped.stopped_at == "a"


def test_continue_run_refuses_a_run_that_is_not_paused() -> None:
    run = agent(Script(say("a"))).run("x")
    with pytest.raises(ValueError, match="not paused"):
        agent(Script()).acontinue_run(run)


def test_aprint_response(capsys: pytest.CaptureFixture[str]) -> None:
    a = agent(Script(call("read_file", {"path": "a"}), say("done")), tools=[read_file])
    asyncio.run(a.aprint_response("read a"))
    out = capsys.readouterr().out
    assert "read_file" in out and "done" in out


class LoopBound(Script):
    """An async client that records the event loop each request runs on."""

    loops: list[Any]

    async def create(self, **kw: Any) -> Any:  # type: ignore[override]
        self.loops = [*getattr(self, "loops", []), asyncio.get_running_loop()]
        return super().create(**kw)


def test_team_arun_runs_members_on_the_callers_loop() -> None:
    member_client = LoopBound(say("member says hi"))
    member = agent(member_client, name="helper")
    coord = Script(call("delegate_to_helper", {"task": "greet"}), say("team done"))
    team = Team([member], Model("c", coord, "openai"), gate=Gate(mode="enforce"))

    async def go() -> Any:
        return asyncio.get_running_loop(), await team.arun("greet")

    loop, run = asyncio.run(go())
    assert run.content == "team done" and member_client.loops == [loop]
    # the sync path still delegates with run()
    sync_team = Team([agent(Script(say("ok")), name="helper")], Model("c", Script(
        call("delegate_to_helper", {"task": "t"}), say("done")), "openai"))  # fmt: skip
    assert sync_team.run("t").content == "done"


def test_nested_sync_run_keeps_the_coordinators_memory_user(tmp_path: Any) -> None:
    db = SqliteDb(tmp_path / "m.db")
    member = agent(Script(say("hi")), name="helper")
    coord = Script(
        call("delegate_to_helper", {"task": "greet"}),
        call("update_user_memory", {"memory": "likes tea"}),
        say("done"),
    )
    team = Team([member], Model("c", coord, "openai"), db=db, enable_agentic_memory=True)
    team.run("hi", user_id="ana")
    assert db.get_memories("ana") == ["likes tea"]


def test_sync_hooks_and_approval_run_off_the_event_loop() -> None:
    threads: list[bool] = []

    def on_loop() -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    def hook(run: Any) -> None:
        threads.append(on_loop())

    def approve(call_: Any) -> bool:
        threads.append(on_loop())
        return True

    gate = Gate([require_approval(["read_file"])], mode="enforce")
    a = agent(Script(call("read_file", {"path": "a"}), say("ok")), tools=[read_file],
              gate=gate, approval=approve, pre_hooks=[hook], post_hooks=[hook])  # fmt: skip
    run = asyncio.run(a.arun("x"))
    assert run.content == "ok" and threads == [False, False, False]


def test_sync_run_refuses_an_async_client() -> None:
    with pytest.raises(RuntimeError, match="arun"):
        agent(AsyncScript(say("a"))).run("x")
    with pytest.raises(RuntimeError, match="arun"):
        agent(WrappedAsync(say("a"))).run("x")


def test_approved_lifts_approvable_rules_only() -> None:
    box = ToolBox(gate=Gate([deny_tools(["read_file"])], mode="enforce"))
    box.add("read_file", read_file)
    assert box.call("read_file", {"path": "x"}, approved=True) == "contents of x"
    gate = Gate(mode="enforce")
    gate.engage_kill_switch("operator")
    halted = ToolBox(gate=gate)
    halted.add("read_file", read_file)
    with pytest.raises(ActionBlocked):
        halted.call("read_file", {"path": "x"}, approved=True)


def test_arun_stream_paths() -> None:
    gate = Gate([require_approval(["read_file"])], mode="enforce")
    a = agent(Script(call("read_file", {"path": "a"}), say("ok")), tools=[read_file], gate=gate)

    async def go() -> list[RunEvent]:
        run = await a.arun("x")
        assert run.status == "paused"
        return [ev.event async for ev in a.acontinue_run(run, {"read_file": False}, stream=True)]

    kinds = asyncio.run(go())
    assert RunEvent.tool_call_blocked in kinds and kinds[-1] == RunEvent.run_completed
    fb = agent(Down(), fallback_models=[Model("b", AsyncScript(say("ok")), "openai")])

    async def stream() -> list[RunEvent]:
        return [ev.event async for ev in fb.arun("go", stream=True)]

    assert RunEvent.model_fallback in asyncio.run(stream())


def test_arun_post_hook_error_and_raising_tool() -> None:
    def bad(run: Any) -> None:
        raise ValueError("boom")

    async def broken(path: str) -> str:
        """Fails."""
        raise OSError("disk")

    a = agent(Script(call("broken", {"path": "a"}), say("ok")), tools=[broken], post_hooks=[bad])
    run = asyncio.run(a.arun("x"))
    assert run.tool_calls[0].is_error and "disk" in (run.tool_calls[0].result or "")
    assert run.hook_errors and "boom" in run.hook_errors[0]


def test_misuse_of_an_async_client_does_not_fall_back() -> None:
    a = agent(AsyncScript(say("a")), fallback_models=[Model("b", Script(say("b")), "openai")],
              fallback_on=lambda exc: True)  # fmt: skip
    with pytest.raises(RuntimeError, match="arun"):
        a.run("x")


def test_closing_an_async_stream_early_ends_the_run() -> None:
    from contextlib import aclosing

    client = Script(call("read_file", {"path": "a"}), say("done"))
    a = agent(client, tools=[read_file])

    async def first() -> RunEvent:
        async with aclosing(a.arun("x", stream=True)) as events:
            async for ev in events:
                return ev.event
        raise AssertionError("no events")

    assert asyncio.run(first()) == RunEvent.run_started
    assert client.requests == []  # closed before the first model request
