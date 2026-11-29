"""Tests for the agent SDK: models, storage, schema, approval, events, team, workflow."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aeon.agents import (
    Agent,
    Model,
    ProviderError,
    RunEvent,
    SqliteDb,
    is_transient,
    resolve_model,
)
from aeon.agents.schema import OutputSchema
from aeon.axioms import Gate
from aeon.axioms.builtin import deny_tools, require_approval


class Script:
    """A fake Chat Completions client that replays replies and records requests."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=self)

    def create(self, **kw: Any) -> Any:
        self.requests.append(json.loads(json.dumps(kw, default=str)))
        return self.replies.pop(0)


def say(text: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def call(name: str, args: dict[str, Any], cid: str = "c1") -> dict[str, Any]:
    tc = {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
    msg = {"role": "assistant", "content": None, "tool_calls": [tc]}
    return {"choices": [{"message": msg}], "usage": {"total_tokens": 5}}


def read_file(path: str) -> str:
    """Read a file."""
    return f"contents of {path}"


def delete_file(path: str) -> str:
    """Delete a file."""
    return f"deleted {path}"


# -- models ------------------------------------------------------------------------------


def test_resolve_model_strings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    m = resolve_model("openrouter:openai/gpt-4o-mini")
    assert (m.id, m.wire, m.provider) == ("openai/gpt-4o-mini", "openai", "openrouter")
    assert resolve_model("ollama:qwen2.5:3b").id == "qwen2.5:3b"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    assert resolve_model("anthropic:claude-x").wire == "anthropic"
    assert resolve_model("compatible:m", base_url="http://127.0.0.1:1/v1").provider == "compatible"
    assert resolve_model(m) is m


@pytest.mark.parametrize(
    ("spec", "message"),
    [("gpt-4o", "provider:model"), ("nope:x", "unknown provider"), ("groq:x", "GROQ_API_KEY"),
     ("compatible:x", "needs base_url")],
)  # fmt: skip
def test_resolve_model_errors(monkeypatch: pytest.MonkeyPatch, spec: str, message: str) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(ValueError, match=message):
        resolve_model(spec)


# -- storage -----------------------------------------------------------------------------


def test_sqlite_db(tmp_path: Path) -> None:
    db = SqliteDb(tmp_path / "sub" / "a.db")
    for i in range(3):
        db.add_run(run_id=f"r{i}", session_id="s", agent="a", user_id="u", input=f"q{i}",
                   output=f"a{i}", status="completed", tokens=i)  # fmt: skip
    db.add_run(run_id="x", session_id="t", agent="b", user_id=None, input="q", output=None,
               status="paused", tokens=0)  # fmt: skip
    assert [r["input"] for r in db.get_runs("s", 2)] == ["q1", "q2"]
    assert len(db.get_runs("s")) == 3
    assert set(db.sessions()) == {"s", "t"} and db.sessions("b") == ["t"]
    db.add_memory("u", "likes tea")
    assert db.get_memories("u") == ["likes tea"]
    assert json.loads(db.export())["memories"]
    assert db.clear_memories("u") == 1 and db.get_memories("u") == []
    assert "a.db" in repr(db)
    db.close()


# -- schema ------------------------------------------------------------------------------


@dataclass
class Report:
    revenue: int
    note: str = ""


class FakePydantic:
    @classmethod
    def model_json_schema(cls) -> dict[str, Any]:
        return {"type": "object", "required": ["x"]}

    @classmethod
    def model_validate(cls, value: dict[str, Any]) -> Any:
        if "x" not in value:
            raise ValueError("x missing")
        return SimpleNamespace(x=value["x"], model_dump=lambda: value)


def test_output_schema_kinds() -> None:
    s = OutputSchema.of(Report)
    assert s.json_schema["required"] == ["revenue"] and "JSON schema" in s.instruction()
    assert s.parse('```json\n{"revenue": 3, "extra": 1}\n```') == Report(3)
    with pytest.raises(ValueError, match="missing required"):
        s.parse("{}")
    with pytest.raises(ValueError, match="not valid JSON"):
        s.parse("no")
    with pytest.raises(ValueError, match="not an object"):
        s.parse("[1]")
    assert OutputSchema.of({"type": "object"}).parse('{"a": 1}') == {"a": 1}
    p = OutputSchema.of(FakePydantic)
    assert p.parse('{"x": 2}').x == 2
    with pytest.raises(ValueError, match="did not match"):
        p.parse('{"y": 2}')
    with pytest.raises(TypeError):
        OutputSchema.of(int)


def test_agent_structured_output_with_one_retry() -> None:
    client = Script(say("not json"), say('{"revenue": 10}'))
    agent = Agent("m", [read_file], client=client, output_schema=Report)
    run = agent.run("fill it")
    assert run.status == "completed" and run.content == Report(10)
    assert "JSON schema" in client.requests[0]["messages"][0]["content"]
    assert "Reply with only the JSON object" in client.requests[1]["messages"][-1]["content"]


def test_agent_structured_output_gives_up() -> None:
    run = Agent("m", client=Script(say("x"), say("y")), output_schema=Report).run("go")
    assert run.status == "stopped" and run.stop_reason == "bad_output" and run.text == "y"


# -- approval ----------------------------------------------------------------------------


def _approval_gate() -> Gate:
    return Gate([require_approval(["delete_file"])], mode="enforce")


def test_pause_and_continue_approved() -> None:
    client = Script(call("delete_file", {"path": "p"}), say("done"))
    agent = Agent("m", [delete_file], gate=_approval_gate(), client=client)
    run = agent.run("delete p")
    assert run.status == "paused" and [c.name for c in run.pending] == ["delete_file"]
    assert len(client.requests) == 1
    out = agent.continue_run(run, approve={"delete_file": True})
    assert out.status == "completed" and out.content == "done"
    assert out.tool_calls[0].result == "deleted p" and out.tool_calls[0].approved
    assert client.requests[1]["messages"][-1]["content"] == "deleted p"
    assert agent.gate.approver is None  # one-shot approval removed
    with pytest.raises(ValueError, match="not paused"):
        agent.continue_run(out)


def test_continue_denied_and_callable_approval() -> None:
    client = Script(call("delete_file", {"path": "p"}), say("ok, not deleted"))
    agent = Agent("m", [delete_file], gate=_approval_gate(), client=client)
    out = agent.continue_run(agent.run("delete p"), approve=False)
    assert out.tool_calls[0].blocked and "did not approve" in out.tool_calls[0].result

    seen: list[str] = []
    yes = Agent("m", [delete_file], gate=_approval_gate(),
                client=Script(call("delete_file", {"path": "q"}), say("deleted")),
                approval=lambda c: seen.append(c.name) or True)  # fmt: skip
    assert yes.run("go").tool_calls[0].result == "deleted q" and seen == ["delete_file"]

    client = Script(call("delete_file", {"path": "q"}), say("fine"))
    no = Agent("m", [delete_file], gate=_approval_gate(), client=client, approval="deny")
    r = no.run("go")
    assert r.tool_calls[0].blocked and r.status == "completed"


# -- events, printing, debug -------------------------------------------------------------


def test_stream_events_and_print_response(capsys: pytest.CaptureFixture[str]) -> None:
    gate = Gate([deny_tools(["delete_file"])], mode="enforce")
    client = Script(call("read_file", {"path": "a"}), say("summary"))
    agent = Agent("m", [read_file, delete_file], gate=gate, client=client, debug=True)
    kinds = [e.event for e in agent.run("go", stream=True)]
    assert kinds == [
        RunEvent.run_started, RunEvent.model_request_started, RunEvent.model_request_completed,
        RunEvent.tool_call_started, RunEvent.tool_call_completed,
        RunEvent.model_request_started, RunEvent.model_request_completed, RunEvent.run_completed,
    ]  # fmt: skip
    assert "[aeon:agent] RunStarted" in capsys.readouterr().err

    agent.model.client.replies = [call("delete_file", {"path": "p"})]
    agent.debug = False
    out = agent.print_response("go")
    printed = capsys.readouterr().out
    assert "delete_file" in printed and "BLOCKED" in printed and "[stopped: safe_state]" in printed
    assert out.status == "stopped"


def test_print_paused_and_structured(capsys: pytest.CaptureFixture[str]) -> None:
    agent = Agent("m", [delete_file], gate=_approval_gate(),
                  client=Script(call("delete_file", {"path": "p"})))  # fmt: skip
    assert agent.print_response("x").status == "paused"
    assert "needs approval" in capsys.readouterr().out
    s = Agent("m", client=Script(say('{"revenue": 1}')), output_schema=Report)
    s.print_response("x")
    assert '"revenue": 1' in capsys.readouterr().out


def test_cli_app(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    client = Script(say("hello"), call("delete_file", {"path": "p"}), say("deleted it"))
    agent = Agent("m", [delete_file], gate=_approval_gate(), client=client)
    monkeypatch.setattr("sys.stdin", io.StringIO("hi\n\ndelete p\ny\nexit\n"))
    agent.cli_app()
    out = capsys.readouterr().out
    assert "hello" in out and "deleted it" in out
    # the second turn carries the first one, without the system message
    assert [m["role"] for m in client.requests[1]["messages"]][:2] == ["user", "assistant"]
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    agent.cli_app()  # EOF ends the chat


# -- context: history, memory, datetime --------------------------------------------------


def test_history_memory_and_datetime(tmp_path: Path) -> None:
    db = SqliteDb(tmp_path / "a.db")
    client = Script(call("update_user_memory", {"memory": "likes tea"}), say("noted"), say("tea"))
    agent = Agent("m", client=client, db=db, add_history_to_context=True,
                  enable_agentic_memory=True, add_datetime_to_context=True,
                  instructions=["be brief"])  # fmt: skip
    assert "update_user_memory" in agent.toolbox.tools
    agent.run("I like tea", session_id="s", user_id="u")
    assert db.get_memories("u") == ["likes tea"]
    agent.run("what do I like?", session_id="s", user_id="u")
    msgs = client.requests[2]["messages"]
    system = msgs[0]["content"]
    assert "be brief" in system and "UTC" in system and "- likes tea" in system
    assert msgs[1] == {"role": "user", "content": "I like tea"}
    assert msgs[2] == {"role": "assistant", "content": "noted"}
    assert agent._update_user_memory("x") == "Saved."
    agent._memory_user = None
    assert "nothing was saved" in agent._update_user_memory("x")
    with pytest.raises(ValueError, match="db="):
        Agent("m", client=client, enable_agentic_memory=True)


def test_anthropic_system_and_repr() -> None:
    script = SimpleNamespace(requests=[])

    def create(**kw: Any) -> Any:
        script.requests.append(kw)
        return {"content": [{"type": "text", "text": "ok"}]}

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    agent = Agent("m", client=client, instructions="sys", name="a1")
    assert agent.run("hi").content == "ok"
    assert script.requests[0]["system"] == "sys" and "tools" not in script.requests[0]
    assert "a1" in repr(agent) and isinstance(agent.model, Model)


# -- fallback models ---------------------------------------------------------------------


class Sink:
    """An audit sink that keeps the records in memory."""

    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, Any]]] = []

    def emit(self, kind: str, data: Any) -> None:
        self.records.append((kind, dict(data)))


class Down:
    """A Chat Completions client whose every request fails."""

    def __init__(self, exc: Exception | None = None) -> None:
        self.calls = 0
        self.exc = exc or ProviderError("HTTP 503: overloaded", 503)
        self.chat = SimpleNamespace(completions=self)

    def create(self, **kw: Any) -> Any:
        self.calls += 1
        raise self.exc


def test_fallback_model_answers_and_the_run_stays_on_it() -> None:
    sink = Sink()
    primary = Down()
    backup = Script(call("read_file", {"path": "a"}), say("done"))
    agent = Agent(
        Model("primary", primary, "openai", "p1"),
        tools=[read_file],
        gate=Gate(audit=sink),
        fallback_models=[Model("backup", backup, "openai", "p2")],
    )
    events = list(agent.run("go", stream=True))
    run = events[-1].run
    assert run is not None and run.status == "completed" and run.content == "done"
    assert run.model == "backup" and primary.calls == 1  # step 2 went straight to backup
    [failure] = run.fallbacks
    assert failure["step"] == 1 and failure["next"] == "backup" and "503" in failure["error"]
    assert (failure["provider"], failure["next_provider"]) == ("p1", "p2")
    assert [e.event for e in events].count(RunEvent.model_fallback) == 1
    assert [r[1]["model"] for r in sink.records if r[0] == "model_fallback"] == ["primary"]
    assert backup.requests[0]["model"] == "backup"
    backup.replies.append(say("again"))
    assert agent.run("again").model == "backup"
    assert primary.calls == 2  # a new run starts on the primary


def test_fallback_strips_provider_fields_from_the_conversation() -> None:
    reasoning = {"role": "assistant", "content": "x", "reasoning_details": [{"t": 1}]}
    backup = Script(say("ok"))
    agent = Agent(
        Model("a", Down(TimeoutError("slow")), "openai"),
        fallback_models=[Model("b", backup, "openai")],
        gate=Gate(),
    )
    agent.run([{"role": "user", "content": "hi"}, reasoning, {"role": "user", "content": "go"}])
    assert all("reasoning_details" not in m for m in backup.requests[0]["messages"])


def test_portable_keeps_standard_messages_api_blocks() -> None:
    from aeon.agents.loop import _portable

    turn = {"role": "assistant", "content": [{"type": "thinking"}, {"type": "text", "text": "a"}]}
    out = _portable([turn, {"role": "user", "content": "hi"}, "raw"], "anthropic")
    assert out[0]["content"] == [{"type": "text", "text": "a"}]
    assert out[1:] == [{"role": "user", "content": "hi"}, "raw"]


def test_no_fallback_on_errors_every_model_would_repeat() -> None:
    second = Down()
    agent = Agent(
        Model("a", Down(ProviderError("HTTP 400: context too long", 400)), "openai"),
        fallback_models=[Model("b", second, "openai")],
        gate=Gate(),
    )
    with pytest.raises(ProviderError, match="400"):
        agent.run("go")
    assert second.calls == 0
    custom = Agent(
        Model("a", Down(ProviderError("HTTP 400", 400)), "openai"),
        fallback_models=[Model("b", Script(say("ok")), "openai")],
        fallback_on=lambda exc: True,
        gate=Gate(),
    )
    assert custom.run("go").content == "ok"


def test_fallback_raises_the_last_error_when_every_model_fails() -> None:
    second = Down()
    agent = Agent(
        Model("a", Down(), "openai"), fallback_models=[Model("b", second, "openai")], gate=Gate()
    )
    with pytest.raises(ProviderError, match="503"):
        agent.run("go")
    assert second.calls == 1


def test_no_fallback_once_the_kill_switch_is_engaged() -> None:
    gate = Gate()

    class Killed(Down):
        def create(self, **kw: Any) -> Any:
            gate.engage_kill_switch("operator")
            return super().create(**kw)

    second = Down()
    agent = Agent(Model("a", Killed(), "openai"), fallback_models=[Model("b", second, "openai")],
                  gate=gate)  # fmt: skip
    with pytest.raises(ProviderError):
        agent.run("go")
    assert second.calls == 0


@pytest.mark.parametrize(
    ("exc", "expected"),
    [(ProviderError("unreachable"), True), (ProviderError("x", 503), True),
     (ProviderError("x", 429), True), (ProviderError("x", 404), True),
     (ProviderError("x", 400), False), (ProviderError("x", 401), False),
     (TimeoutError(), True), (ConnectionRefusedError(), True), (TypeError("bug"), False),
     (type("APIConnectionError", (Exception,), {})(), True),
     (type("APIStatusError", (Exception,), {"status_code": 502})(), True),
     (type("BadRequestError", (Exception,), {"status_code": 400})(), False)],
)  # fmt: skip
def test_is_transient(exc: BaseException, expected: bool) -> None:
    assert is_transient(exc) is expected


def test_fallback_models_must_share_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    with pytest.raises(ValueError, match="share the primary"):
        Agent(Model("a", Script(), "openai"), fallback_models=["anthropic:some-model"])


def test_gate_emit_never_raises_on_a_broken_sink_and_guards_gate_kinds() -> None:
    class Broken:
        def emit(self, kind: str, data: Any) -> None:
            raise OSError("disk full")

    gate = Gate(audit=Broken())
    gate.emit("note", {"x": 1})
    assert gate.counters["gate_errors"] == 1
    Gate().emit("note", {})  # no sink: nothing to do
    for kind in ("decision", "safe_state", "audit.gap"):
        with pytest.raises(ValueError, match="reserved"):
            gate.emit(kind, {})


def test_portable_drops_only_thinking_and_empty_turns() -> None:
    from aeon.agents.loop import _portable

    doc = {"type": "document", "source": {}}
    turns = [
        {"role": "user", "content": [doc, {"type": "text", "text": "read it"}]},
        {"role": "assistant", "content": [{"type": "redacted_thinking"}]},
        {"role": "assistant", "content": []},
    ]
    out = _portable(turns, "anthropic")
    assert out == [turns[0], turns[2]]


def test_fallback_events_are_streamed_when_every_model_fails() -> None:
    agent = Agent(
        Model("a", Down(), "openai"), fallback_models=[Model("b", Down(), "openai")], gate=Gate()
    )
    events = agent.run("go", stream=True)
    assert next(events).event is RunEvent.run_started
    assert next(events).event is RunEvent.model_request_started
    assert next(events).event is RunEvent.model_fallback
    with pytest.raises(ProviderError):
        next(events)


def test_fallback_chain_and_resume_stay_on_the_answering_model() -> None:
    third = Script(call("delete_file", {"path": "x"}), say("done"))
    gate = Gate([require_approval(["delete_file"])], mode="enforce")
    agent = Agent(
        Model("a", Down(), "openai"),
        tools=[delete_file],
        gate=gate,
        fallback_models=[Model("b", Down(TimeoutError()), "openai"), Model("c", third, "openai")],
    )
    paused = agent.run("clean")
    assert paused.status == "paused" and paused.model == "c"
    assert [f["model"] for f in paused.fallbacks] == ["a", "b"]
    done = agent.continue_run(paused, approve=True)
    assert done.status == "completed" and done.model == "c" and len(done.fallbacks) == 2


def test_a_failing_fallback_rule_keeps_the_model_error() -> None:
    def rule(exc: BaseException) -> bool:
        raise KeyError("bug")

    agent = Agent(
        Model("a", Down(), "openai"),
        fallback_models=[Model("b", Script(say("never")), "openai")],
        fallback_on=rule,
        gate=Gate(),
    )
    with pytest.raises(ProviderError, match="503"):
        agent.run("go")


def test_model_fallback_records_keep_the_audit_chain_valid(tmp_path: Path) -> None:
    from aeon.audit import AuditLog, verify

    path = tmp_path / "audit.jsonl"
    with AuditLog(path) as log:
        agent = Agent(
            Model("a", Down(), "openai"),
            fallback_models=[Model("b", Script(say("ok")), "openai")],
            gate=Gate(audit=log),
        )
        assert agent.run("go").content == "ok"
    report = verify(path)
    assert report.ok and report.records >= 1
