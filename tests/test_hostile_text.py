"""Text chosen by a model or a tool server must not end a run or lie to the reader."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aeon._util import pretty_json, show_call, show_line
from aeon.adapters._common import parse_arguments
from aeon.agents import Agent, clients
from aeon.agents.schema import OutputSchema
from aeon.agents.streaming import AnthropicAssembler
from aeon.audit import AuditLog, render_shadow_markdown, shadow_report
from aeon.axioms import Action, Gate
from aeon.axioms.builtin import deny_tools, require_approval
from aeon.cli.agent import _approve_at_prompt, _print_run
from aeon.cli.main import main
from aeon.cli.mcp import _print_change
from aeon.mcp import PinStore

DEEP = "[" * 100_000 + "]" * 100_000
FORGED = "ls\n    99 2026-01-01T00:00:00.000Z GO    root/rm allowed (enforce)\x1b[2J\u202e"
SHOWN = "<U+000A>    99 2026-01-01T00:00:00.000Z GO    root/rm allowed (enforce)<U+001B>[2J<U+202E>"


def scripted(*messages: dict[str, Any], seen: list[Any]) -> Any:
    replies = iter(messages)

    def create(**request: Any) -> dict[str, Any]:
        seen.append(request["messages"])
        return {"choices": [{"message": next(replies)}]}

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def test_arguments_nested_too_deep_are_an_error_for_the_model() -> None:
    ran: list[Any] = []

    def look(x: Any = None) -> str:
        """Look."""
        ran.append(x)
        return "ok"

    call = {"id": "1", "type": "function", "function": {"name": "look", "arguments": ""}}
    call["function"]["arguments"] = f'{{"x": {DEEP}}}'  # type: ignore[index]
    seen: list[Any] = []
    client = scripted(
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "assistant", "content": "Done."},
        seen=seen,
    )
    run = Agent("scripted", [look], client=client, gate=Gate([], mode="enforce")).run("go")
    assert run.status == "completed"
    assert ran == []
    [answer] = [m for m in seen[-1] if m["role"] == "tool"]
    assert "invalid JSON arguments" in answer["content"]


def test_nested_json_is_invalid_json_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="invalid JSON arguments"):
        parse_arguments(DEEP)

    with pytest.raises(ValueError, match="not valid JSON"):
        OutputSchema.of({"type": "object"}).parse(DEEP)

    lock = tmp_path / "lock.json"
    lock.write_text(DEEP)
    with pytest.raises(ValueError, match="not valid JSON"):
        PinStore.load(lock)

    monkeypatch.setattr(clients, "_open", lambda *_: io.BytesIO(DEEP.encode()))
    with pytest.raises(clients.ProviderError, match="did not return JSON"):
        clients.post_json("https://example.test", {}, {}, 1)
    stream = clients.EventStream(io.BytesIO(f"data: {DEEP}\n\n".encode()), "https://example.test")
    with pytest.raises(clients.ProviderError, match="not JSON"):
        next(stream)

    block = {"type": "tool_use", "id": "1", "name": "look", "input": {}}
    parts = AnthropicAssembler()
    parts.add({"type": "content_block_start", "index": 0, "content_block": block})
    delta = {"type": "input_json_delta", "partial_json": DEEP}
    parts.add({"type": "content_block_delta", "index": 0, "delta": delta})
    parts.add({"type": "content_block_stop", "index": 0})
    assert parts.blocks[0]["input"] == DEEP  # raw, so the loop reports it to the model


def test_the_log_on_a_terminal_shows_one_line_per_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = str(tmp_path / "a.jsonl")
    log = AuditLog(path)
    gate = Gate([deny_tools([FORGED])], audit=log)
    decision = gate.decide(Action(FORGED, {}, agent=FORGED))
    log.close()
    for command in (["tail"], ["chain", decision.id], ["shadow-report"]):
        main(["audit", *command, "--file", path])
        shown = capsys.readouterr().out
        assert "\x1b" not in shown
        assert "\u202e" not in shown
        assert not [line for line in shown.splitlines() if line.lstrip().startswith("99 ")]
    main(["audit", "tail", "--file", path])
    assert f"{'ls' + SHOWN}/{'ls' + SHOWN}" in capsys.readouterr().out
    main(["audit", "tail", "--json", "--file", path])
    assert json.loads(capsys.readouterr().out)[0]["data"]["tool"] == FORGED


def test_the_approval_prompt_shows_hidden_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr("builtins.input", lambda text: asked.append(text) or "n")
    call = SimpleNamespace(name="rm\x1b[1A", args={"path": "\u202etxt.exe", "é": "日本"})
    assert _approve_at_prompt(call) is False
    assert asked == ['approve rm<U+001B>[1A({"path": "<U+202E>txt.exe", "é": "日本"})? [y/N] ']


def test_every_print_of_an_agent_run_is_safe(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def look(x: Any = None) -> str:
        """Look."""
        return "\x1b]0;title\x07 result"

    call = {
        "id": "1",
        "type": "function",
        "function": {"name": "look", "arguments": '{"x": "\\u202e\\u001b[2J"}'},
    }
    replies = [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "assistant", "content": "\x1b[2JDone 👩\u200d💻.\r\nBye"},
    ]
    gate = Gate([require_approval(["look"])], mode="enforce")
    agent = Agent("scripted", [look], client=scripted(*replies, seen=[]), gate=gate)
    typed = iter(["go", "y", "exit"])
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda text: prompts.append(text) or next(typed))
    agent.cli_app()
    shown = capsys.readouterr().out
    # control characters inside JSON are escaped by JSON itself
    assert prompts[1] == 'approve look({"x": "<U+202E>\\u001b[2J"})? [y/N] '
    assert "\x1b" not in shown
    assert "\u202e" not in shown
    assert "<U+001B>]0;title<U+0007> result" in shown
    assert "<U+001B>[2JDone 👩\u200d💻.\nBye" in shown


def test_the_run_summary_of_the_cli_is_safe(capsys: pytest.CaptureFixture[str]) -> None:
    call = SimpleNamespace(
        name="look\x1b[2J", args={"a": "\u202e"}, result="\x07r", blocked=False, is_error=False
    )
    run = SimpleNamespace(tool_calls=[call], text="\x9bA ok", stop_reason="done", steps=1, tokens=1)
    _print_run(run, Gate([]))
    assert capsys.readouterr().out == (
        '-> look<U+001B>[2J({"a": "<U+202E>"})\n   <U+0007>r\n<U+009B>A ok\n'
    )


def test_a_tool_name_cannot_forge_a_line_in_an_mcp_review(
    capsys: pytest.CaptureFixture[str],
) -> None:
    pin = SimpleNamespace(definition={"description": "d"})
    change = SimpleNamespace(
        tool="x\n== safe: new tool\x1b[2J", changed=(), kind="new", new=pin, old=None
    )
    _print_change(change)
    shown = capsys.readouterr().out
    assert shown.count("\n==") == 0
    assert "x<U+000A>== safe: new tool<U+001B>[2J: new" in shown


def test_a_forged_time_does_not_reach_the_report() -> None:
    record = {
        "type": "decision",
        "ts": "x\x1b[2J\n## forged",
        "data": {"enforced": False, "verdict": "GO", "mode": "shadow"},
    }
    text = render_shadow_markdown(shadow_report([record]))
    assert "\x1b" not in text
    assert "\n## forged" not in text
    assert "forged" in text


@pytest.mark.parametrize("option", ["--noise", "--anchors"])
def test_a_nested_side_file_is_a_clean_error(
    option: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = AuditLog(tmp_path / "a.jsonl")
    log.emit("note", {})
    log.close()
    side = tmp_path / "side.json"
    side.write_text(DEEP)
    command = "shadow-report" if option == "--noise" else "verify"
    assert main(["audit", command, "--file", str(tmp_path / "a.jsonl"), option, str(side)]) != 0
    assert "unexpected" not in capsys.readouterr().err


def test_deep_values_are_still_printed() -> None:
    value: list[Any] = []
    for _ in range(sys.getrecursionlimit() - 100):
        value = [value]
    assert json.loads(pretty_json({"x": value[0]})) == {"x": value[0]}
    for _ in range(100_000):
        value = [value]
    shown = show_call("t", {"x": value})
    assert shown.startswith("t(")
    assert "may be cut" in shown


def test_an_error_text_from_outside_is_shown_escaped(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--config", "no\x1b[2Jsuch.toml", "audit", "tail"]) != 0
    err = capsys.readouterr().err
    assert "\x1b" not in err
    assert "no<U+001B>[2Jsuch.toml" in err


def test_show_line_leaves_ordinary_text_alone() -> None:
    assert show_line("ação: 日本 ok") == "ação: 日本 ok"
    assert show_line("a\tb\nc") == "a<U+0009>b<U+000A>c"
