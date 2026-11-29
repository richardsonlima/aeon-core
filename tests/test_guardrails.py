"""Tests for input and output guardrails and pre-run and post-run hooks."""

from __future__ import annotations

import re
from typing import Any

import pytest

from aeon.agents import Agent, Model, RunEvent, SqliteDb
from aeon.agents.guardrails import check, deny_pattern, max_length, user_texts
from aeon.agents.loop import WITHHELD, WITHHELD_INPUT
from aeon.axioms import Gate
from aeon.axioms.builtin import require_approval
from tests.test_agent_sdk import Script, Sink, call, delete_file, read_file, say


def agent(script: Script, **kw: Any) -> Agent:
    kw.setdefault("gate", Gate(mode="enforce"))
    return Agent(Model("m", script, "openai"), **kw)


# -- the guardrail functions -------------------------------------------------------------


def test_builtin_guardrails() -> None:
    assert deny_pattern("secret")("a SECRET plan") == "matches 'secret'"
    assert deny_pattern(re.compile("x"), "no x")("y") is None
    assert max_length(3)("abc") is None
    assert max_length(3)("abcd") == "longer than 3 characters (4)"
    with pytest.raises(ValueError):
        max_length(-1)


def test_check_fails_closed_and_keeps_no_text() -> None:
    def broken(text: str) -> str | None:
        raise RuntimeError(f"cannot parse {text}")

    rejection = check([broken], ["my password is hunter2"], "input")
    assert rejection is not None
    assert rejection.reason == "guardrail raised RuntimeError"
    assert "hunter2" not in str(rejection.to_dict())
    assert rejection.length == 22 and len(rejection.digest) == 16
    assert check([lambda t: ""], ["x"], "output") is not None  # "" is a reason too
    assert check([lambda t: None], ["x", "y"], "input") is None


def test_user_texts_reads_strings_and_text_blocks() -> None:
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "skip"},
        {"role": "user", "content": [{"type": "text", "text": "two"}, {"type": "image"}]},
    ]
    assert user_texts(messages) == ["one", "two"]


# -- input guardrails --------------------------------------------------------------------


def test_input_guardrail_stops_before_the_model_is_called() -> None:
    sink = Sink()
    script = Script(say("never"))
    a = agent(script, gate=Gate(audit=sink), input_guardrails=[deny_pattern("rm -rf", "shell")])
    events = list(a.run("please rm -rf /", stream=True))
    run = events[-1].run
    assert run is not None
    assert (run.status, run.stop_reason) == ("stopped", "input_rejected")
    assert run.content is None and run.rejection is not None
    assert run.rejection.reason == "shell" and run.rejection.guardrail == "deny_pattern"
    assert script.requests == []
    tripped = [e for e in events if e.event is RunEvent.guardrail_tripped]
    assert tripped[0].data["stage"] == "input"
    [record] = [d for k, d in sink.records if k == "guardrail"]
    assert record["agent"] == "agent" and record["run_id"] == run.run_id
    assert "rm -rf" not in str(record)


def test_input_guardrail_checks_every_user_message_of_a_list() -> None:
    a = agent(Script(say("never")), input_guardrails=[deny_pattern("forbidden")])
    turn = [
        {"role": "user", "content": [{"type": "text", "text": "forbidden"}]},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "fine"},
    ]
    assert a.run(turn).stop_reason == "input_rejected"


# -- output guardrails -------------------------------------------------------------------


def test_output_guardrail_withholds_the_answer_everywhere(tmp_path: Any) -> None:
    db = SqliteDb(tmp_path / "s.db")
    a = agent(
        Script(say("the key is sk-123")),
        db=db,
        session_id="s1",
        output_guardrails=[deny_pattern("sk-", "leaks a key")],
    )
    run = a.run("what is the key?")
    assert (run.status, run.stop_reason) == ("stopped", "output_rejected")
    assert run.content is None and run.text is None
    assert all("sk-123" not in str(m.get("content")) for m in run.messages)
    assert db.get_runs("s1", 5)[0]["output"] is None


def test_output_guardrail_runs_before_schema_parsing_and_never_retries() -> None:
    script = Script(say("not json, and secret"))
    a = agent(script, output_schema={"type": "object"}, output_guardrails=[deny_pattern("secret")])
    run = a.run("go")
    assert run.stop_reason == "output_rejected" and len(script.requests) == 1


def test_output_guardrail_passes_a_clean_answer() -> None:
    a = agent(Script(say("hello")), output_guardrails=[max_length(10)])
    run = a.run("hi")
    assert run.status == "completed" and run.content == "hello" and run.rejection is None


# -- hooks -------------------------------------------------------------------------------


def test_hooks_run_once_around_a_paused_and_resumed_run() -> None:
    seen: list[str] = []
    gate = Gate([require_approval(["delete_file"])], mode="enforce")
    a = agent(
        Script(call("delete_file", {"path": "x"}), say("done")),
        tools=[delete_file],
        gate=gate,
        pre_hooks=[lambda run: seen.append(f"pre:{run.input}")],
        post_hooks=[lambda run: seen.append(f"post:{run.status}")],
        input_guardrails=[lambda text: seen.append("guard") or None],
    )
    paused = a.run("clean up")
    assert paused.status == "paused" and seen == ["pre:clean up", "guard"]
    done = a.continue_run(paused, approve=True)
    assert done.status == "completed"
    assert seen == ["pre:clean up", "guard", "post:completed"]


def test_post_hooks_see_a_rejected_run() -> None:
    seen: list[str] = []
    a = agent(
        Script(),
        input_guardrails=[max_length(1)],
        post_hooks=[lambda run: seen.append(run.stop_reason)],
    )
    a.run("too long")
    assert seen == ["input_rejected"]


def test_a_failing_post_hook_is_recorded_and_the_run_is_kept(tmp_path: Any) -> None:
    sink = Sink()
    db = SqliteDb(tmp_path / "s.db")

    def explode(run: Any) -> None:
        raise RuntimeError("metrics down")

    seen: list[str] = []
    a = agent(
        Script(say("hi")),
        gate=Gate(audit=sink),
        db=db,
        session_id="s1",
        post_hooks=[explode, lambda run: seen.append("second")],
    )
    run = a.run("hello")
    assert run.status == "completed" and run.content == "hi"
    assert run.hook_errors == ["explode: RuntimeError: metrics down"]
    assert seen == ["second"]
    assert db.get_runs("s1", 5)[0]["output"] == "hi"
    assert [d["hook"] for k, d in sink.records if k == "hook_error"] == ["explode"]


def test_a_failing_pre_hook_raises_before_anything_runs() -> None:
    script = Script(say("never"))

    def refuse(run: Any) -> None:
        raise PermissionError("no")

    with pytest.raises(PermissionError):
        agent(script, pre_hooks=[refuse]).run("hi")
    assert script.requests == []


def test_pre_hook_can_read_and_change_the_messages() -> None:
    script = Script(say("ok"))

    def tag(run: Any) -> None:
        run.messages[-1]["content"] += " [from web]"

    agent(script, pre_hooks=[tag]).run("hi")
    assert script.requests[0]["messages"][-1]["content"] == "hi [from web]"


def test_tools_still_go_through_the_gate_with_guardrails() -> None:
    a = agent(
        Script(call("read_file", {"path": "a"}), say("done")),
        tools=[read_file],
        input_guardrails=[max_length(100)],
        output_guardrails=[max_length(100)],
    )
    run = a.run("read a")
    assert run.status == "completed" and run.tool_calls[0].result == "contents of a"


class Messages:
    """A fake Messages API client."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.messages = self

    def create(self, **kw: Any) -> Any:
        return self.replies.pop(0)


def test_output_guardrail_withholds_a_messages_api_answer() -> None:
    reply = {"content": [{"type": "text", "text": "secret"}], "usage": {}}
    a = Agent(
        Model("m", Messages(reply), "anthropic"),
        gate=Gate(),
        output_guardrails=[deny_pattern("secret")],
    )
    run = a.run("hi")
    assert run.stop_reason == "output_rejected"
    assert run.messages[-1]["content"] == [{"type": "text", "text": WITHHELD}]


def test_rejected_input_is_not_saved_in_the_session(tmp_path: Any) -> None:
    db = SqliteDb(tmp_path / "s.db")
    a = agent(Script(), db=db, session_id="s1", input_guardrails=[deny_pattern("hunter2")])
    assert a.run("my password is hunter2").stop_reason == "input_rejected"
    [row] = db.get_runs("s1", 5)
    assert "hunter2" not in row["input"] and row["output"] is None


def test_a_rejected_turn_is_not_replayed_as_history() -> None:
    script = Script(say("fine answer"))
    a = agent(script, input_guardrails=[deny_pattern("badword")])
    out = a.run("badword here")
    assert out.stop_reason == "input_rejected" and out.input == WITHHELD_INPUT
    assert all("badword" not in str(m.get("content")) for m in out.messages)
    history = [m for m in out.messages if m.get("role") != "system"]
    again = a.run([*history, {"role": "user", "content": "a fine question"}])
    assert again.status == "completed" and again.content == "fine answer"


def test_a_pre_hook_cannot_hide_the_turn_from_input_guardrails() -> None:
    def rebuild(run: Any) -> None:
        run.messages = [{**m} for m in run.messages]  # new objects for every message

    a = agent(Script(say("never")), pre_hooks=[rebuild], input_guardrails=[deny_pattern("bad")])
    assert a.run("bad input").stop_reason == "input_rejected"


def test_a_non_string_return_rejects_with_a_clear_reason() -> None:
    rejection = check([lambda text: False], ["x"], "input")  # type: ignore[list-item,return-value]
    assert rejection is not None and "returned bool" in rejection.reason


def test_a_rejection_keeps_the_earlier_conversation() -> None:
    a = agent(Script(say("first answer")), input_guardrails=[deny_pattern("badword")])
    first = a.run("first")
    history = [m for m in first.messages if m.get("role") != "system"]
    out = a.run([*history, {"role": "user", "content": "badword"}])
    assert out.stop_reason == "input_rejected"
    assert [m["content"] for m in out.messages] == ["first", "first answer"]
