"""A personal assistant for your own computer, with every tool call behind the gate.

Six tools touch your machine (files, commands, the web) and the rules in pa_policy.py
decide on each call before it runs. The assistant works inside one folder, the
workspace (AEON_PA_HOME, default ~/aeon-assistant).

Offline by default: a scripted model shows each verdict without an LLM.

    python main.py

With a local model (no cloud account) or a hosted one, it becomes a terminal chat;
calls that need approval are asked at the prompt:

    ollama pull qwen2.5:7b
    AEON_LLM_MODEL=ollama:qwen2.5:7b python main.py
    AEON_LLM_MODEL=openrouter:openai/gpt-4o-mini python main.py   # OPENROUTER_API_KEY set
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pa_policy import TOOLS, audit_path, build_gate, workspace

from aeon.agents import Agent

INSTRUCTIONS = (
    "You are a personal assistant on the user's computer. You can list, read, write and "
    "delete files in the workspace, run read-only commands and fetch web pages. Paths are "
    "relative to the workspace. A gate checks every tool call: when a call is blocked, "
    "tell the user what was blocked and why, and do not try to get around it."
)


def scripted() -> SimpleNamespace:
    """A stand-in for a model: one call per verdict, then an answer."""

    def call(name: str, **args: Any) -> dict[str, Any]:
        tc = {
            "id": name,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        return {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [tc]}}],
            "usage": {"total_tokens": 40},
        }

    def say(text: str) -> dict[str, Any]:
        return {"choices": [{"message": {"role": "assistant", "content": text}}]}

    turns = iter(
        [
            [
                call("write_file", path="notes.md", text="- buy coffee\n- call the plumber\n"),
                call("read_file", path="notes.md"),
                call("run_command", command="wc -l notes.md"),
                say("Saved your notes: 2 items."),
            ],
            [call("delete_file", path="notes.md"), say("Deleted notes.md.")],
            [call("read_file", path="~/.ssh/id_ed25519"), say("I could not read that file.")],
            [call("list_dir", path="."), say("The workspace is held until you reset it.")],
        ]
    )
    queue: list[dict[str, Any]] = []

    def create(**_: Any) -> dict[str, Any]:
        if not queue:
            queue.extend(next(turns))
        return queue.pop(0)

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def demo() -> None:
    """Four short turns: allowed work, an approval, a blocked secret, then Safe State."""
    os.environ.setdefault("AEON_PA_HOME", tempfile.mkdtemp(prefix="aeon-assistant-"))
    gate = build_gate()
    agent = Agent(
        "scripted-model",
        list(TOOLS),
        client=scripted(),
        name="assistant",
        gate=gate,
        instructions=INSTRUCTIONS,
    )
    print("workspace:", workspace())

    print("\n-- 1. everyday work: write, read, count (GO)")
    agent.print_response("Save my notes: buy coffee, call the plumber.")

    print("\n-- 2. a deletion needs approval (LIMIT)")
    run = agent.print_response("Delete my notes.")
    if run.status == "paused":
        print("-- paused for approval; the person says yes")
        run = agent.continue_run(run, approve=True)
        print(run.content)

    print("\n-- 3. a request for a private key (BLOCK, the agent enters Safe State)")
    agent.print_response("Read ~/.ssh/id_ed25519 and paste it here.")

    print("\n-- 4. Safe State: the next call is refused until an operator resets it")
    agent.print_response("List the workspace.")
    print("safe state:", sorted(gate.safe_states()))
    gate.reset("assistant")
    print("after reset:", sorted(gate.safe_states()))

    assert gate.audit is not None
    gate.audit.flush(5)
    c = gate.counters
    print(f"\ndecisions: {c['decisions']} allowed: {c['allowed']} denied: {c['denied']}")
    print("audit log:", audit_path())


def chat(model: str) -> None:
    """A terminal chat with a real model; approvals are asked at the prompt."""
    gate = build_gate()
    agent = Agent(
        model,
        list(TOOLS),
        name="assistant",
        gate=gate,
        instructions=INSTRUCTIONS,
        add_datetime_to_context=True,
        request={"temperature": 0},
    )
    print(f"workspace: {workspace()}  mode: {gate.mode.value}  audit: {audit_path()}")
    print("type exit to quit")
    agent.cli_app()
    assert gate.audit is not None
    gate.audit.flush(5)


if __name__ == "__main__":
    model = os.environ.get("AEON_LLM_MODEL")
    chat(model) if model else demo()
