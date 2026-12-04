"""The assistant's tools as an MCP server, every call behind the gate.

Point any MCP client at this server (OpenClaw, Hermes Agent, a desktop chat app, an IDE)
and turn off the client's own shell and file tools: then every action on your machine
passes through the rules in pa_policy.py, and each decision lands in the audit log.

Run it (the client starts it for you over stdio):

    uv run --with aeon-core --with mcp python gated_mcp.py

Approvals: a call behind a LIMIT rule opens a dialog on macOS (osascript) or Linux
(zenity) when AEON_PA_APPROVER=dialog. Otherwise the call is refused with an id, and the
exact same call passes once after:

    python gated_mcp.py approve <id>

Operator controls, from another terminal (the server reads them before every call):

    python gated_mcp.py status          # mode, kill switch, Safe State, pending approvals
    python gated_mcp.py kill            # refuse every action now
    python gated_mcp.py release         # lift the kill switch
    python gated_mcp.py reset           # take the agent out of Safe State
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pa_policy import TOOLS, build_gate, workspace

from aeon.adapters import ToolBox
from aeon.axioms import ActionBlocked, ActionLimited, Decision

AGENT = os.environ.get("AEON_PA_AGENT", "assistant")


def control_dir() -> Path:
    d = workspace() / ".aeon" / "control"
    (d / "pending").mkdir(parents=True, exist_ok=True)
    (d / "approved").mkdir(parents=True, exist_ok=True)
    return d


def call_key(tool: str, args: dict[str, Any]) -> str:
    """One id per exact call: the tool name and its arguments."""
    raw = json.dumps([tool, args], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def _dialog(text: str) -> bool:
    if platform.system() == "Darwin" and shutil.which("osascript"):
        script = (
            f'display dialog {json.dumps(text)} with title "Æon" '
            'buttons {"Deny", "Allow"} default button "Deny" giving up after 60'
        )
        out = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, check=False
        )
        return "button returned:Allow" in out.stdout and "gave up:true" not in out.stdout
    if shutil.which("zenity"):
        return (
            subprocess.run(
                ["zenity", "--question", "--title=Æon", f"--text={text}", "--timeout=60"],
                check=False,
            ).returncode
            == 0
        )
    return False


def approver(decision: Decision) -> bool:
    """Approve a LIMIT call: a one-time approval on file, or a dialog, else refuse."""
    tool, args = decision.action.tool, dict(decision.action.args)
    key = call_key(tool, args)
    granted = control_dir() / "approved" / key
    if granted.exists():
        granted.unlink()  # one approval, one call
        return True
    if os.environ.get("AEON_PA_APPROVER", "file") == "dialog":
        reasons = "; ".join(decision.reasons)
        return _dialog(f"{AGENT} wants to run {tool}({json.dumps(args)[:300]})\n\n{reasons}")
    pending = control_dir() / "pending" / key
    pending.write_text(json.dumps({"tool": tool, "args": args, "reasons": decision.reasons}))
    return False


GATE = build_gate(approver=approver)
BOX = ToolBox(gate=GATE, agent=AGENT)
for fn in TOOLS:
    BOX.tool(fn)


def apply_controls() -> None:
    """Read the operator's kill switch and reset requests before each call."""
    d = control_dir()
    if (d / "KILL").exists():
        if not GATE.kill_switch.engaged:
            GATE.engage_kill_switch((d / "KILL").read_text().strip() or "operator stop")
    elif GATE.kill_switch.engaged:
        GATE.release_kill_switch()
    if (d / "RESET").exists():
        (d / "RESET").unlink()
        GATE.reset(AGENT)
    status = {
        "mode": GATE.mode.value,
        "kill_switch": GATE.kill_switch.engaged,
        "safe_state": sorted(GATE.safe_states()),
    }
    (d / "status.json").write_text(json.dumps(status))


def _refusal() -> type[Exception]:
    """The SDK's ToolError, whose message reaches the client (a plain error is hidden)."""
    try:
        from mcp.server.mcpserver.exceptions import ToolError  # mcp 2.x
    except ImportError:
        try:
            from mcp.server.fastmcp.exceptions import ToolError  # mcp 1.x
        except ImportError:  # imported without the mcp package (tests)
            return RuntimeError
    return ToolError


def gated(tool: str, args: dict[str, Any]) -> str:
    """Run one tool through the gate; a refusal becomes an error the model can read."""
    apply_controls()
    try:
        result = str(BOX.call(tool, args))
    except ActionLimited as exc:
        key = call_key(tool, args)
        raise _refusal()(
            f"Æon: needs approval ({'; '.join(exc.decision.reasons)}). Ask the user to "
            f"run `python gated_mcp.py approve {key}`, then make the same call again."
        ) from None
    except ActionBlocked as exc:
        raise _refusal()(f"Æon blocked this action: {'; '.join(exc.decision.reasons)}") from None
    finally:
        assert GATE.audit is not None
        GATE.audit.flush(2)
    return result


def serve() -> None:
    try:  # mcp 2.x
        from mcp.server.mcpserver import MCPServer as Server
    except ImportError:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP as Server

    mcp = Server(
        "aeon-assistant",
        instructions=(
            "File, command and web tools for the user's computer. Æon checks every call; "
            "when a call is refused, tell the user why and do not try to get around it."
        ),
    )

    @mcp.tool()
    def list_dir(path: str = ".") -> str:
        """List the files in a folder of the workspace."""
        return gated("list_dir", {"path": path})

    @mcp.tool()
    def read_file(path: str) -> str:
        """Read a text file of the workspace."""
        return gated("read_file", {"path": path})

    @mcp.tool()
    def write_file(path: str, text: str, overwrite: bool = False) -> str:
        """Write a text file in the workspace. Set overwrite to replace an existing file."""
        return gated("write_file", {"path": path, "text": text, "overwrite": overwrite})

    @mcp.tool()
    def delete_file(path: str) -> str:
        """Delete a file of the workspace (needs the user's approval)."""
        return gated("delete_file", {"path": path})

    @mcp.tool()
    def run_command(command: str) -> str:
        """Run a read-only command (ls, cat, grep, df, ...) in the workspace. No shell."""
        return gated("run_command", {"command": command})

    @mcp.tool()
    def fetch_url(url: str) -> str:
        """Fetch a web page or API over http(s); unknown hosts need the user's approval."""
        return gated("fetch_url", {"url": url})

    print(f"aeon-assistant: workspace {workspace()}, mode {GATE.mode.value}", file=sys.stderr)
    mcp.run()


def control(cmd: str, arg: str | None) -> int:
    d = control_dir()
    if cmd == "kill":
        (d / "KILL").write_text(arg or "operator stop")
    elif cmd == "release":
        (d / "KILL").unlink(missing_ok=True)
    elif cmd == "reset":
        (d / "RESET").write_text("reset")
    elif cmd == "approve":
        src = d / "pending" / str(arg)
        if not arg or not src.exists():
            print(f"no pending call {arg!r}", file=sys.stderr)
            return 1
        print("approved once:", src.read_text())
        src.rename(d / "approved" / arg)
    elif cmd != "status":
        print(__doc__, file=sys.stderr)
        return 2
    status = d / "status.json"
    print("server:", status.read_text() if status.exists() else "(no call yet)")
    print("kill file:", (d / "KILL").exists(), " reset requested:", (d / "RESET").exists())
    for p in sorted((d / "pending").iterdir()):
        print("pending", p.name, p.read_text())
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(control(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None))
    serve()
