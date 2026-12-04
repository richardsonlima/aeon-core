"""Tools and policy shared by the personal-assistant example.

The assistant works inside one folder, the workspace (``AEON_PA_HOME``, default
``~/aeon-assistant``). Six tools touch your machine: list, read, write and delete files,
run a command and fetch a URL. Every call goes through the gate, which applies these rules:

==========================  =======  =====================================================
Rule                        Verdict  What it stops
==========================  =======  =====================================================
inside_workspace            BLOCK    paths outside the workspace, ``..``, symlinks out
no_secrets                  BLOCK    ``.ssh``, ``.aws``, ``.env``, keys, ``.netrc``, ...
allowed_commands            BLOCK    any program not on the read-only list, find -exec
public_urls_only            BLOCK    non-http(s) URLs, localhost, private and metadata IPs
unknown_hosts_need_approval LIMIT    hosts not on ``AEON_PA_HOSTS``
changes_need_approval       LIMIT    deleting a file, overwriting a file
==========================  =======  =====================================================

A BLOCK in enforce mode also puts the agent in Safe State: it does nothing more until an
operator resets it. A LIMIT runs only when a person approves that exact call.

The rules decide on the arguments only: they do no I/O, so they stay fast and testable.
"""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import subprocess
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from aeon.audit import AuditLog
from aeon.axioms import Action, AxiomSpec, Gate, Level

FILE_TOOLS = ("list_dir", "read_file", "write_file", "delete_file")
DEFAULT_HOSTS = "pypi.org,api.github.com,en.wikipedia.org,wttr.in"
# read-only programs; run without a shell, inside the workspace
COMMANDS = frozenset(
    [
        "ls",
        "cat",
        "head",
        "tail",
        "wc",
        "grep",
        "find",
        "sort",
        "uniq",
        "date",
        "cal",
        "df",
        "du",
        "uptime",
        "whoami",
        "uname",
        "pwd",
        "echo",
    ]
)
SECRET = re.compile(
    r"(^|[/\\])(\.ssh|\.aws|\.gnupg|\.kube|\.docker|\.config[/\\]gh)([/\\]|$)"
    r"|(^|[/\\])\.env(\.|$)|(^|[/\\])\.netrc$|(^|[/\\])\.git-credentials$"
    r"|id_(rsa|dsa|ecdsa|ed25519)|\.(pem|key|p12|pfx|kdbx)$|credentials|secrets?\b",
    re.IGNORECASE,
)
MAX_OUTPUT = 8_000


def workspace() -> Path:
    """The folder the assistant may touch (``AEON_PA_HOME``, default ``~/aeon-assistant``)."""
    root = Path(os.environ.get("AEON_PA_HOME", "~/aeon-assistant")).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def allowed_hosts() -> frozenset[str]:
    """Hosts the assistant may fetch without asking (``AEON_PA_HOSTS``, comma separated)."""
    raw = os.environ.get("AEON_PA_HOSTS", DEFAULT_HOSTS)
    return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())


def _resolve(path: str) -> Path:
    p = Path(path).expanduser()
    return (p if p.is_absolute() else workspace() / p).resolve()


def _inside(path: str) -> bool:
    return _resolve(path).is_relative_to(workspace())


def _command_paths(command: str) -> list[str]:
    """Arguments of a command that look like paths (not flags)."""
    return [t for t in shlex.split(command)[1:] if not t.startswith("-")]


# -- tools -----------------------------------------------------------------------------


def list_dir(path: str = ".") -> str:
    """List the files in a folder of the workspace."""
    p = _resolve(path)
    if not p.is_dir():
        return f"not a folder: {path}"
    rows = [
        f"{c.name}/" if c.is_dir() else f"{c.name}  ({c.stat().st_size} bytes)"
        for c in sorted(p.iterdir())
        if not c.name.startswith(".")
    ]
    return "\n".join(rows) or "(empty)"


def read_file(path: str) -> str:
    """Read a text file of the workspace."""
    p = _resolve(path)
    if not p.is_file():
        return f"no such file: {path}"
    return p.read_text(encoding="utf-8", errors="replace")[:MAX_OUTPUT]


def write_file(path: str, text: str, overwrite: bool = False) -> str:
    """Write a text file in the workspace. Set overwrite to replace an existing file."""
    p = _resolve(path)
    if p.exists() and not overwrite:
        return f"{path} exists; call again with overwrite=true to replace it"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return f"wrote {len(text)} characters to {path}"


def delete_file(path: str) -> str:
    """Delete a file of the workspace."""
    p = _resolve(path)
    if not p.is_file():
        return f"no such file: {path}"
    p.unlink()
    return f"deleted {path}"


def run_command(command: str) -> str:
    """Run a read-only command (ls, cat, grep, df, ...) in the workspace. No shell."""
    proc = subprocess.run(
        shlex.split(command),
        cwd=workspace(),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    out = (proc.stdout + proc.stderr)[:MAX_OUTPUT]
    return out if proc.returncode == 0 else f"exit {proc.returncode}\n{out}"


def fetch_url(url: str) -> str:
    """Fetch a web page or API over http(s) and return the start of the body as text."""
    req = urllib.request.Request(url, headers={"User-Agent": "aeon-assistant-example"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read(20_000).decode("utf-8", errors="replace")[:MAX_OUTPUT]


TOOLS: tuple[Callable[..., Any], ...] = (
    list_dir,
    read_file,
    write_file,
    delete_file,
    run_command,
    fetch_url,
)

# -- rules -----------------------------------------------------------------------------


def inside_workspace(action: Action) -> bool | str:
    """File paths stay inside the workspace (symlinks and .. resolved)."""
    path = str(action.args.get("path", "."))
    return _inside(path) or f"{path!r} is outside the workspace {workspace()}"


def no_secrets(action: Action) -> bool | str:
    """No tool touches keys, tokens or credential files."""
    for value in action.args.values():
        if isinstance(value, str) and action.tool != "write_file" and SECRET.search(value):
            return f"{value!r} looks like a secret or credential file"
    if action.tool == "write_file" and SECRET.search(str(action.args.get("path", ""))):
        return "writing to a credential file"
    return True


def allowed_commands(action: Action) -> bool | str:
    """Only read-only programs, only on workspace paths, no find -exec or -delete."""
    command = str(action.args.get("command", ""))
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return f"cannot parse the command: {exc}"
    if not argv:
        return "empty command"
    if argv[0] not in COMMANDS:
        return f"{argv[0]!r} is not on the list of allowed programs"
    if argv[0] == "find" and {"-exec", "-execdir", "-delete", "-ok"} & set(argv):
        return "find may not run or delete files"
    outside = [p for p in _command_paths(command) if ("/" in p or ".." in p) and not _inside(p)]
    return not outside or f"paths outside the workspace: {', '.join(outside)}"


def public_urls_only(action: Action) -> bool | str:
    """Only http(s), never localhost, private networks or cloud metadata addresses."""
    url = urllib.parse.urlsplit(str(action.args.get("url", "")))
    if url.scheme not in ("http", "https"):
        return f"scheme {url.scheme!r} is not allowed"
    host = (url.hostname or "").lower()
    if not host or host == "localhost" or host.endswith((".local", ".internal")):
        return f"host {host!r} is not public"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # a name: allowed here, the host list below decides
    return ip.is_global or f"address {host} is not public"


def unknown_hosts_need_approval(action: Action) -> bool | str:
    """Hosts outside AEON_PA_HOSTS need a person to approve the call."""
    host = (urllib.parse.urlsplit(str(action.args.get("url", ""))).hostname or "").lower()
    ok = host in allowed_hosts() or any(host.endswith("." + h) for h in allowed_hosts())
    return action.approved or ok or f"{host} is not on the list of known hosts"


def changes_need_approval(action: Action) -> bool | str:
    """Deleting or overwriting a file needs a person to approve the call."""
    if action.approved:
        return True
    if action.tool == "delete_file":
        return f"deleting {action.args.get('path')!r} needs approval"
    if action.tool == "write_file" and action.args.get("overwrite"):
        return f"overwriting {action.args.get('path')!r} needs approval"
    return True


def rules() -> list[AxiomSpec]:
    """The policy as a list of rules, in the order the gate checks them."""

    def spec(fn: Callable[[Action], bool | str], level: Level, tools: Iterable[str]) -> AxiomSpec:
        doc = (fn.__doc__ or "").strip()
        return AxiomSpec(fn.__name__, fn, level, tools=frozenset(tools), description=doc)

    every = (*FILE_TOOLS, "run_command", "fetch_url")
    return [
        spec(inside_workspace, Level.BLOCK, FILE_TOOLS),
        spec(no_secrets, Level.BLOCK, every),
        spec(allowed_commands, Level.BLOCK, ["run_command"]),
        spec(public_urls_only, Level.BLOCK, ["fetch_url"]),
        spec(unknown_hosts_need_approval, Level.LIMIT, ["fetch_url"]),
        spec(changes_need_approval, Level.LIMIT, ["delete_file", "write_file"]),
    ]


def audit_path() -> Path:
    """The audit log (``AEON_AUDIT``, default ``<workspace>/.aeon/audit.jsonl``)."""
    return Path(os.environ.get("AEON_AUDIT", str(workspace() / ".aeon" / "audit.jsonl")))


def build_gate(*, approver: Callable[[Any], bool] | None = None) -> Gate:
    """The gate for the assistant: enforce by default, ``AEON_MODE=shadow`` to only record."""
    path = audit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = os.environ.get("AEON_MODE", "enforce")
    return Gate(rules(), mode=mode, audit=AuditLog(str(path)), approver=approver, include_args=True)
