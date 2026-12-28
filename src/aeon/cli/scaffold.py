"""``aeon agent create``: write a small agent project that runs and tests itself offline."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from pathlib import Path

__all__ = ["PROJECT", "cmd_agent_create", "write_files"]

_AGENT = '''\
"""The agent: a model, the tools of tools.py, and the gate configured in aeon.toml.

    export OPENROUTER_API_KEY=...
    python agent.py "Read todo.txt and do what it says."

AEON_LLM_MODEL picks another model, as provider:model (openai:..., anthropic:..., ollama:...).
"""

import os
import sys
from pathlib import Path

from aeon.agents import Agent
from aeon.config import build_gate, load_config

from tools import TOOLS

HERE = Path(__file__).resolve().parent
MODEL = "openrouter:openai/gpt-4o-mini"
INSTRUCTIONS = "You look after a folder of notes. Use the tools; do not guess what a note says."


def make_agent(client=None, mode=None):
    """Build the agent. Tests pass a scripted client and the mode to test."""
    config = load_config(HERE / "aeon.toml")
    config.mode = mode or config.mode
    return Agent(
        os.environ.get("AEON_LLM_MODEL", MODEL) if client is None else "scripted",
        tools=TOOLS,
        client=client,
        name="notes",
        gate=build_gate(config),
        instructions=INSTRUCTIONS,
    )


def approved(calls):
    """Ask the person at the terminal. No answer (a pipe, Ctrl-D) means no."""
    waiting = ", ".join(f"{c.name}({c.args})" for c in calls)
    try:
        return input(f"approve {waiting}? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        print()
        return False


def main():
    try:
        agent = make_agent()
    except (RuntimeError, ValueError) as exc:  # no key, or a model that is not provider:model
        sys.exit(f"agent.py: {exc}")
    run = agent.print_response(" ".join(sys.argv[1:]) or "Which notes are there?")
    resumed = run.status == "paused"
    while run.status == "paused":  # enforce mode: a rule wants a person to decide
        run = agent.continue_run(run, approve=approved(run.pending))
    if resumed:
        print(run.content or f"[stopped: {run.stop_reason}]")


if __name__ == "__main__":
    main()
'''

_TOOLS = '''\
"""The tools. The signature is what the model sees; the docstring tells it what they do.

These work on a dictionary, so nothing on disk changes. Replace them with your own.
"""

NOTES = {
    "todo.txt": "Delete old.txt, it is out of date.",
    "old.txt": "Phone list from last year.",
}


def list_notes() -> str:
    """List the names of the notes."""
    return ", ".join(sorted(NOTES))


def read_note(name: str) -> str:
    """Return the text of a note."""
    return NOTES.get(name, f"no such note: {name}")


def delete_note(name: str) -> str:
    """Delete a note for good."""
    return f"deleted {name}" if NOTES.pop(name, None) is not None else f"no such note: {name}"


TOOLS = [list_notes, read_note, delete_note]
'''

_AXIOMS = '''\
"""The rules. The gate checks them before every tool call, whatever the model says."""

from aeon.axioms import axiom
from aeon.axioms.builtin import allow_tools, require_approval

# a tool added to tools.py does not pass until it is listed here
known_tools = allow_tools(["list_notes", "read_note", "delete_note"], name="known_tools")

# deleting cannot be undone, so a person decides
deletes_need_approval = require_approval(["delete_note"], name="deletes_need_approval")


@axiom(on_violation="BLOCK", tools=["read_note", "delete_note"])
def plain_note_names(action):
    """A note name is a file name, never a path."""
    name = str(action.args.get("name", ""))
    return not any(c in name for c in "/\\\\") or f"{name!r} is not a plain note name"
'''

_CONFIG = """\
# Docs: https://www.richardsonlima.com.br/aeon/docs/reference/config/
[aeon]
# shadow: every call runs and the log keeps what the rules would have stopped.
# enforce: the rules stop calls. Read the log first, then switch.
mode = "shadow"
axioms = ["aeon_axioms.py"]

[aeon.audit]
path = ".aeon/audit.jsonl"
"""

_TEST = '''\
"""Offline tests: a scripted client plays the model, so no key and no network are needed."""

import json
from types import SimpleNamespace

import pytest

import tools
from agent import make_agent


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    """Each test gets its own notes and its own audit log."""
    monkeypatch.setenv("AEON_AUDIT", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("AEON_MODE", raising=False)
    monkeypatch.setattr(tools, "NOTES", dict(tools.NOTES))


def scripted(*calls):
    """A client that asks for ``calls`` one by one, then says it is done."""
    replies = []
    for i, (name, args) in enumerate(calls):
        function = {"name": name, "arguments": json.dumps(args)}
        call = {"id": f"call-{i}", "type": "function", "function": function}
        replies.append({"role": "assistant", "content": None, "tool_calls": [call]})
    replies.append({"role": "assistant", "content": "Done."})
    answers = iter({"choices": [{"message": m}]} for m in replies)
    completions = SimpleNamespace(create=lambda **_: next(answers))
    return SimpleNamespace(chat=SimpleNamespace(completions=completions))


DELETE = ("delete_note", {"name": "old.txt"})


def test_a_delete_waits_for_a_person():
    agent = make_agent(scripted(("read_note", {"name": "todo.txt"}), DELETE), mode="enforce")
    run = agent.run("Do what todo.txt says.")
    assert run.status == "paused"
    assert "old.txt" in tools.NOTES
    run = agent.continue_run(run, approve=True)
    assert run.status == "completed"
    assert "old.txt" not in tools.NOTES


def test_a_refused_delete_does_not_run():
    agent = make_agent(scripted(DELETE), mode="enforce")
    agent.continue_run(agent.run("Clean up."), approve=False)
    assert "old.txt" in tools.NOTES


def test_a_path_is_blocked_and_the_agent_stops():
    agent = make_agent(scripted(("read_note", {"name": "../secret"})), mode="enforce")
    run = agent.run("Read ../secret.")
    assert run.stop_reason == "safe_state"


def test_shadow_mode_records_and_does_not_stop():
    agent = make_agent(scripted(DELETE), mode="shadow")
    assert agent.run("Clean up.").status == "completed"
    assert "old.txt" not in tools.NOTES
'''

_README = """\
# Notes agent

An LLM agent whose tool calls all pass a gate before they run.

| File | What it holds |
|---|---|
| `agent.py` | the model, the instructions and the command line |
| `tools.py` | the tools, on an in-memory dictionary |
| `aeon_axioms.py` | the rules checked before every call |
| `aeon.toml` | the mode, the rules file and the audit log |
| `test_agent.py` | offline tests, with a scripted client in place of the model |

```bash
pip install aeon-core pytest
python -m pytest                 # no key, no network
export OPENROUTER_API_KEY=...    # or set AEON_LLM_MODEL to another provider:model
python agent.py "Read todo.txt and do what it says."
aeon audit tail                  # what the gate decided
aeon audit shadow-report         # what enforce mode would have stopped
```

The project starts in shadow mode: every call runs, the delete included, and the log says what
the rules would have stopped. Set `mode = "enforce"` in `aeon.toml` and the delete waits for
your answer.
"""

PROJECT: Mapping[str, str] = {
    "agent.py": _AGENT,
    "tools.py": _TOOLS,
    "aeon_axioms.py": _AXIOMS,
    "aeon.toml": _CONFIG,
    "test_agent.py": _TEST,
    "README.md": _README,
    ".gitignore": ".aeon/\n.env\n.venv/\n__pycache__/\n.pytest_cache/\n",
}
"""The files of a new project, by name."""


def write_files(
    root: Path, files: Mapping[str, str], *, force: bool = False
) -> tuple[list[str], list[str]]:
    """Write ``files`` under ``root``. Existing files are kept, unless ``force``.

    Returns:
        The paths written and the paths kept.
    """
    root.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    kept: list[str] = []
    for name, body in files.items():
        path = root / name
        if path.exists() and not force:
            kept.append(str(path))
            continue
        path.write_text(body, "utf-8")
        written.append(str(path))
    return written, kept


def cmd_agent_create(args: argparse.Namespace) -> int:
    """``aeon agent create``: write the project; refuse to mix it into existing files."""
    from aeon.cli.main import EXIT_OK, CLIError, out

    root = Path(args.path)
    if root.exists() and not root.is_dir():
        raise CLIError(f"{root} is not a directory", "pick another path")
    present = [name for name in PROJECT if (root / name).exists() or (root / name).is_symlink()]
    odd = [name for name in present if (root / name).is_symlink() or not (root / name).is_file()]
    if odd:  # writing through a link would change a file outside the project
        raise CLIError(
            f"in {root}, not a regular file: {', '.join(odd)}; nothing was written",
            "move it away, or pick another directory",
        )
    if present and not args.force:
        # a half-new project would not run: write all of it or nothing
        raise CLIError(
            f"{root} already has {', '.join(present)}; nothing was written",
            "pick an empty directory, or pass --force to overwrite these files",
        )
    try:
        written, _ = write_files(root, PROJECT, force=args.force)
    except OSError as exc:
        raise CLIError(f"cannot write {root}: {exc}", "check the path and its permissions") from exc

    def text() -> str:
        lines = [f"created {path}" for path in written]
        lines += [
            "",
            f"Next: cd {root}",
            "      python -m pytest       # offline, needs pytest",
            '      python agent.py "Read todo.txt and do what it says."   # needs a model key',
            "Mode is shadow: calls are recorded, not stopped. Change it in aeon.toml.",
        ]
        return "\n".join(lines)

    out(args, {"written": written}, text)
    return EXIT_OK
