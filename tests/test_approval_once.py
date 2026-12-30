"""One approval runs one call, once."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from aeon.adapters import ToolBox
from aeon.agents import Agent
from aeon.agents.loop import RunOutput
from aeon.axioms import Gate, enforce
from aeon.axioms.builtin import require_approval
from tests.test_agent_sdk import Script, call, say

TWO = [("c1", "/prod/database"), ("c2", "/tmp/scratch")]


def batch(calls: list[tuple[str, str]]) -> dict[str, Any]:
    reply = call("delete_file", {"path": calls[0][1]}, calls[0][0])
    for cid, path in calls[1:]:
        more = call("delete_file", {"path": path}, cid)
        reply["choices"][0]["message"]["tool_calls"] += more["choices"][0]["message"]["tool_calls"]
    return reply


def paused(calls: list[tuple[str, str]]) -> tuple[Agent, RunOutput, list[str]]:
    deleted: list[str] = []

    def delete_file(path: str) -> str:
        deleted.append(path)
        return "ok"

    gate = Gate([require_approval(["delete_file"])], mode="enforce")
    agent = Agent("m", [delete_file], gate=gate, client=Script(batch(calls), say("done")))
    run = agent.run("clean up")
    assert run.status == "paused"
    return agent, run, deleted


def test_the_terminal_asks_and_answers_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    deleted: list[str] = []

    def delete_file(path: str) -> str:
        deleted.append(path)
        return "ok"

    said = iter(["clean up", "n", "y", "exit"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(said))
    gate = Gate([require_approval(["delete_file"])], mode="enforce")
    Agent("m", [delete_file], gate=gate, client=Script(batch(TWO), say("done"))).cli_app()
    assert deleted == ["/tmp/scratch"]


def test_a_call_is_answered_by_its_id() -> None:
    agent, run, deleted = paused(TWO)
    done = agent.continue_run(run, {"c1": False, "c2": True})
    assert (done.status, deleted) == ("completed", ["/tmp/scratch"])
    assert [c.approved for c in done.tool_calls] == [False, True]


@pytest.mark.parametrize(
    ("calls", "answer"),
    [
        (TWO, {"delete_file": True}),
        ([("same", "/a"), ("same", "/b")], {"same": True}),
        ([("delete_file", "/a"), ("c2", "/b")], {"delete_file": True}),
    ],
    ids=["one name", "one id", "an id that is a tool name"],
)
def test_a_yes_that_names_two_calls_runs_nothing(
    calls: list[tuple[str, str]], answer: dict[str, bool]
) -> None:
    agent, run, deleted = paused(calls)
    with pytest.raises(ValueError, match="names 2 pending calls"):
        agent.continue_run(run, answer)
    assert (run.status, deleted) == ("paused", [])
    assert agent.continue_run(run, approve=True).status == "completed"  # says yes to both
    assert len(deleted) == 2


@pytest.mark.parametrize("answer", [{}, {"other": True}, {"delete_file": False}, {"c1": False}])
def test_a_call_without_a_yes_is_refused(answer: dict[str, bool]) -> None:
    agent, run, deleted = paused(TWO)
    done = agent.continue_run(run, answer)
    assert deleted == [] and all(c.blocked for c in done.tool_calls)


def test_a_no_wins_over_a_yes_for_the_same_call() -> None:
    agent, run, deleted = paused(TWO[:1])
    agent.continue_run(run, {"delete_file": True, "c1": False})
    assert deleted == []


def test_two_resumes_at_once_run_the_tool_once() -> None:
    sent: list[int] = []

    async def transfer(amount: int) -> str:
        sent.append(amount)
        await asyncio.sleep(0.01)
        return "sent"

    async def go() -> list[Any]:
        gate = Gate([require_approval(["transfer"])], mode="enforce")
        script = Script(call("transfer", {"amount": 500}), say("done"), say("done"))
        agent = Agent("m", [transfer], gate=gate, client=script)
        run = await agent.arun("pay")
        resumed = (agent.acontinue_run(run), agent.acontinue_run(run))
        return list(await asyncio.gather(*resumed, return_exceptions=True))

    first, second = asyncio.run(go())
    assert first.status == "completed"
    assert isinstance(second, ValueError)
    assert sent == [500]


def test_a_resume_that_was_dropped_is_not_tried_again() -> None:
    agent, run, deleted = paused(TWO[:1])
    stream = agent.continue_run(run, True, stream=True)
    next(stream)  # the event of the tool that ran
    stream.close()
    assert deleted == ["/prod/database"]
    for answer in (True, False):
        with pytest.raises(ValueError, match="resumed only once"):
            agent.continue_run(run, answer)
    assert deleted == ["/prod/database"]


def test_an_old_call_id_refuses_the_call_of_a_later_pause() -> None:
    deleted: list[str] = []

    def delete_file(path: str) -> str:
        deleted.append(path)
        return "ok"

    script = Script(batch(TWO[1:]), batch(TWO[:1]), say("done"))
    gate = Gate([require_approval(["delete_file"])], mode="enforce")
    agent = Agent("m", [delete_file], gate=gate, client=script)
    run = agent.continue_run(agent.run("clean up"), {"c2": True})
    assert run.status == "paused"
    agent.continue_run(run, {"c2": True})  # the same request again
    assert deleted == ["/tmp/scratch"]


def test_calls_that_share_an_id_are_answered_together() -> None:
    agent, run, deleted = paused([("same", "/a"), ("same", "/b")])
    with pytest.raises(ValueError, match="by the same call_id"):
        agent.continue_run(run, {"same": True})
    agent.continue_run(run, True)
    assert deleted == ["/a", "/b"]


@pytest.mark.parametrize("use_async", [False, True])
def test_an_answer_does_not_carry_over_to_a_later_pause(use_async: bool) -> None:
    deleted: list[str] = []

    def delete_file(path: str) -> str:
        deleted.append(path)
        return "ok"

    gate = Gate([require_approval(["delete_file"])], mode="enforce")
    first, second = (call("delete_file", {"path": p}, i) for i, p in (("c1", "/tmp"), ("c2", "/")))
    agent = Agent("m", [delete_file], gate=gate, client=Script(first, second, say("done")))
    run = agent.run("clean up")
    late: Any = (
        agent.acontinue_run(run, True) if use_async else agent.continue_run(run, True, stream=True)
    )
    agent.continue_run(run, True)
    assert run.status == "paused"
    with pytest.raises(ValueError, match="other calls"):
        asyncio.run(late) if use_async else list(late)
    assert (run.status, deleted) == ("paused", ["/tmp"])
    agent.continue_run(run, {"c2": False})
    assert deleted == ["/tmp"]


@pytest.mark.parametrize("approval", ["pause", "deny", lambda _call: True])
def test_an_approval_needed_inside_a_tool_does_not_run_the_tool_again(approval: Any) -> None:
    pushed: list[str] = []
    gate = Gate([require_approval(["restart"])], mode="enforce")

    @enforce(gate=gate)
    def restart(host: str) -> str:
        pushed.append("restarted")
        return "ok"

    def deploy(build: str) -> str:
        pushed.append(build)
        return restart("web")

    script = Script(call("deploy", {"build": "b1"}), say("needs a person"))
    run = Agent("m", [deploy], gate=gate, client=script, approval=approval).run("ship")
    assert (run.status, pushed) == ("completed", ["b1"])
    (made,) = run.tool_calls
    assert made.blocked and not made.approval_required and "restart" in made.result


def test_a_gate_next_to_a_tool_box_is_not_ignored() -> None:
    strict, script = Gate(mode="enforce"), Script()
    for box in (ToolBox(gate=Gate()), ToolBox()):
        with pytest.raises(ValueError, match="its own gate"):
            Agent("m", box, gate=strict, client=script)
    assert Agent("m", ToolBox(gate=strict), gate=strict, client=script).gate is strict
