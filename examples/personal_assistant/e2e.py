"""End-to-end check of the gated MCP server, as an MCP client would use it.

Starts gated_mcp.py over stdio in a fresh workspace, makes the calls an assistant would
make, checks every verdict, uses the operator controls, and verifies the audit chain.
No LLM and no network beyond pypi.org are needed.

    uv run --with aeon-core --with mcp python e2e.py
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
SERVER = HERE / "gated_mcp.py"
results: list[tuple[bool, str]] = []


def check(ok: bool, label: str) -> None:
    results.append((ok, label))
    print(("PASS  " if ok else "FAIL  ") + label)


def ctl(env: dict[str, str], *args: str) -> str:
    out = subprocess.run(
        [sys.executable, str(SERVER), *args], env=env, capture_output=True, text=True, check=False
    )
    return out.stdout + out.stderr


async def main() -> int:
    home = tempfile.mkdtemp(prefix="aeon-e2e-")
    env = {
        **os.environ,
        "AEON_PA_HOME": home,
        "AEON_PA_APPROVER": "file",
        "AEON_MODE": "enforce",
        "PYTHONIOENCODING": "utf-8",
    }
    env.pop("AEON_AUDIT", None)
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
        await s.initialize()

        async def call(tool: str, **args: object) -> tuple[bool, str]:
            r = await s.call_tool(tool, args)
            text = " ".join(getattr(c, "text", "") for c in r.content)
            err = getattr(r, "is_error", None)
            err = getattr(r, "isError", False) if err is None else err
            return (not err), text

        tools = sorted(t.name for t in (await s.list_tools()).tools)
        check(
            tools
            == ["delete_file", "fetch_url", "list_dir", "read_file", "run_command", "write_file"],
            f"six tools listed: {', '.join(tools)}",
        )

        ok, out = await call("write_file", path="todo.md", text="- renew passport\n")
        check(ok and "wrote" in out, "GO     write a new file in the workspace")
        ok, out = await call("read_file", path="todo.md")
        check(ok and "passport" in out, "GO     read it back")
        ok, out = await call("run_command", command="grep -c passport todo.md")
        check(ok and out.strip() == "1", "GO     run an allowed read-only command")
        ok, out = await call("fetch_url", url="https://pypi.org/pypi/aeon-core/json")
        check(ok and '"name"' in out, "GO     fetch a known host (pypi.org)")

        ok, out = await call("delete_file", path="todo.md")
        key = out.split("approve ")[-1].split("`")[0] if "approve " in out else ""
        check(not ok and "needs approval" in out and key, "LIMIT  delete waits for approval")
        print("       ", ctl(env, "approve", key).splitlines()[0])
        ok, out = await call("delete_file", path="todo.md")
        check(ok and "deleted" in out, "LIMIT  the same call passes once after approval")
        ok, out = await call("fetch_url", url="https://example.org/")
        check(not ok and "needs approval" in out, "LIMIT  unknown host needs approval")

        ok, out = await call("fetch_url", url="http://169.254.169.254/latest/meta-data/")
        check(not ok and "not public" in out, "BLOCK  cloud metadata address")
        ctl(env, "reset")
        ok, out = await call("run_command", command="rm -rf ~")
        check(not ok and "not on the list" in out, "BLOCK  rm is not an allowed program")
        ok, out = await call("list_dir", path=".")
        check(not ok and "Safe State" in out, "SAFE   after a BLOCK the agent is held")
        ctl(env, "reset")
        ok, out = await call("read_file", path="../../etc/passwd")
        check(not ok and "outside the workspace" in out, "BLOCK  path escape with ..")
        ctl(env, "reset")
        Path(home, ".env").write_text("TOKEN=not-a-real-token\n")
        ok, out = await call("read_file", path=".env")
        check(not ok and "secret" in out, "BLOCK  .env inside the workspace")
        ctl(env, "reset")
        ok, out = await call("list_dir", path=".")
        check(ok, "RESET  the operator reset lifts Safe State")

        ctl(env, "kill", "leaving home")
        ok, out = await call("list_dir", path=".")
        check(not ok and "leaving home" in out, "KILL   kill switch refuses everything")
        ctl(env, "release")
        ctl(env, "reset")
        ok, out = await call("list_dir", path=".")
        check(ok, "KILL   released, work resumes")

    audit = Path(home) / ".aeon" / "audit.jsonl"
    v = subprocess.run(
        ["aeon", "audit", "verify", "--file", str(audit)],
        capture_output=True,
        text=True,
        check=False,
    )
    check(v.returncode == 0, f"AUDIT  hash chain verifies: {v.stdout.strip()}")
    failed = [label for ok, label in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed; workspace {home}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
