"""``aeon mcp``: put the gate in front of a third-party MCP server and manage its pins.

Not to be confused with ``aeon runtime mcp`` (the gate itself as an MCP server) or
``aeon docs mcp`` (these docs as an MCP server).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

__all__ = ["add_parser", "show_text"]

DEFAULT_LOCK = "aeon-mcp.lock.json"
_BIDI = {chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200E, 0x200F)}


def show_text(text: str) -> str:
    """``text`` with every invisible, control or direction character shown as ``<U+XXXX>``.

    A description that hides instructions from a human reviewer in such characters shows
    them here. Newlines and tabs are kept.
    """
    out = []
    for ch in text:
        if ch in "\n\t":
            out.append(ch)
        elif ch in _BIDI or unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp"):
            out.append(f"<U+{ord(ch):04X}>")
        else:
            out.append(ch)
    return "".join(out)


def _error(message: str, hint: str | None = None) -> Exception:
    from aeon.cli.main import CLIError

    return CLIError(message, hint)


def _command(args: argparse.Namespace) -> list[str]:
    cmd = list(args.upstream or [])
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise _error(
            "no upstream server command",
            "put the server's command after --, e.g. aeon mcp proxy --server files -- "
            "npx -y @modelcontextprotocol/server-filesystem /tmp, or give --url",
        )
    return cmd


_VAR = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEADER = re.compile(r"[A-Za-z0-9-]{1,64}")


def _headers(specs: list[str] | None) -> dict[str, str]:
    """``NAME=VARIABLE`` pairs: each header's value is read from the environment.

    Errors name the header at most, never the rest of the text: a value typed by
    mistake in place of a variable name must not end up in a terminal or a CI log.
    """
    headers: dict[str, str] = {}
    for spec in specs or ():
        name, sep, var = spec.partition("=")
        name, var = name.strip(), var.strip()
        if not sep or not _HEADER.fullmatch(name) or not _VAR.fullmatch(var):
            shown = name if sep and _HEADER.fullmatch(name) else "?"  # no '=': maybe a value
            raise _error(
                f"bad --header for {shown}: expected NAME=ENV_VARIABLE",
                "the part after = is the name of an environment variable, not the value",
            )
        value = os.environ.get(var)
        if value is None:
            raise _error(
                f"the environment variable named for header {name} is not set",
                "a header's value always comes from the environment, never the command line",
            )
        headers[name] = value
    return headers


def _upstream(args: argparse.Namespace) -> Any:
    from aeon.mcp.proxy import Upstream, upstream_env

    url = getattr(args, "url", None)
    rest = [a for a in (args.upstream or []) if a != "--"]
    try:
        if url:
            if rest:
                raise _error("give either --url or a command after --, not both")
            return Upstream(url=url, headers=_headers(args.header))
        if args.header:
            raise _error("--header goes with --url")
        cmd = _command(args)
        return Upstream(cmd[0], tuple(cmd[1:]), env=upstream_env(args.env or ()))
    except ValueError as exc:
        raise _error(str(exc)) from None


def _pins(args: argparse.Namespace, *, must_exist: bool = False) -> Any:
    from aeon.mcp import PinStore

    path = Path(args.lock)
    if must_exist and not path.is_file():
        raise _error(f"no lock file at {path}", "run aeon mcp approve first, or pass --lock")
    try:
        return PinStore.load(path)
    except ValueError as exc:
        raise _error(str(exc), "fix or remove the lock file") from None


def _leaf(exc: BaseException) -> BaseException:
    """The first error inside an exception group (anyio wraps transport errors in one)."""
    while isinstance(getattr(exc, "exceptions", None), tuple) and exc.exceptions:  # type: ignore[attr-defined]
        exc = exc.exceptions[0]  # type: ignore[attr-defined]
    return exc


def _why(exc: BaseException, upstream: Any) -> str:
    """What went wrong, without the text of an HTTP error (it may hold the URL's query)."""
    leaf = _leaf(exc)
    if upstream.url is not None:
        return type(leaf).__name__
    return f"{type(leaf).__name__}: {leaf}"


def _connect(args: argparse.Namespace, pins: Any) -> tuple[Any, Any]:
    """Open the upstream and list it under ``lock``: nothing is pinned by looking."""
    from aeon.axioms import Gate
    from aeon.mcp import GatedMcp
    from aeon.mcp.proxy import UpstreamConnection

    upstream = _upstream(args)
    conn = UpstreamConnection(upstream)
    try:
        session = conn.open()
        mcp = GatedMcp(
            session, server=args.server, gate=Gate(mode="shadow"), pins=pins, pin_policy="lock"
        )
        conn.run(mcp.refresh())
    except Exception as exc:
        conn.close()
        raise _error(f"could not list the server: {_why(exc, upstream)}") from None
    return conn, mcp


def _status_rows(mcp: Any) -> list[dict[str, Any]]:
    rows = []
    with mcp._lock:
        entries = sorted(mcp._entries.values(), key=lambda e: e.tool)
    for e in entries:
        rows.append(
            {
                "tool": e.tool,
                "status": mcp._status(e),
                "desc_sha256": e.pin.desc_sha256,
                "schema_sha256": e.pin.schema_sha256,
            }
        )
    return rows


def _listen(args: argparse.Namespace) -> Any:
    """The address and token of the HTTP front, or ``None`` to serve over stdio."""
    from aeon.mcp.proxy import Listen

    if args.listen is None:
        if args.listen_token is not None:
            raise _error("--listen-token goes with --listen")
        return None
    host, sep, port = args.listen.rpartition(":")
    if not port.isascii() or not port.isdigit() or len(port) > 5 or (sep and not host):
        raise _error("bad --listen: expected PORT or HOST:PORT", "e.g. --listen 8790")
    var = args.listen_token
    if var is None or not _VAR.fullmatch(var):
        raise _error(
            "--listen needs --listen-token VARIABLE",
            "VARIABLE is the name of the environment variable that holds the token "
            "clients must send, not the token",
        )
    if var in (args.env or ()) or var in {h.partition("=")[2].strip() for h in args.header or ()}:
        raise _error("--env or --header would hand the --listen-token variable to the server")
    token = os.environ.get(var)
    if token is None:
        raise _error(
            "the environment variable named by --listen-token is not set",
            "give the variable's name, not the token, and put a random token in it, "
            "e.g. the output of `openssl rand -hex 32`",
        )
    try:
        return Listen(int(port), token, host=host.strip("[]") or "127.0.0.1")
    except ValueError as exc:
        raise _error(str(exc)) from None


def _json_ready(info: dict[str, Any]) -> None:
    print(json.dumps({"event": "ready", **info}), file=sys.stderr, flush=True)


def cmd_mcp_proxy(args: argparse.Namespace) -> int:
    """``aeon mcp proxy``: serve the upstream's tools, every call gated."""
    from aeon.axioms import Level
    from aeon.config import ConfigError, build_gate, load_config
    from aeon.mcp._http import ListenError
    from aeon.mcp.proxy import serve_proxy
    from aeon.runtime.mcp import log

    upstream = _upstream(args)
    listen = _listen(args)
    pins = _pins(args)
    try:
        cfg = load_config(Path(args.config) if args.config else None)
        if args.mode:
            cfg.mode = args.mode
        gate = build_gate(cfg)
    except ConfigError as exc:
        raise _error(str(exc), "check aeon.toml or pass --config") from None
    if upstream.url is not None:
        log(f"upstream: {upstream.origin()} over HTTP, {len(upstream.headers or {})} headers")
    else:
        log(f"upstream: {upstream.command} with {len(upstream.args)} arguments")
    try:
        return serve_proxy(
            upstream,
            server=args.server,
            gate=gate,
            pins=pins,
            pin_policy=args.policy,
            allow=args.allow,
            deny=args.deny or (),
            on_ready=_json_ready if args.json else None,
            timeout=args.timeout,
            schema_level=None if args.check_args is None else Level.parse(args.check_args),
            check_output=args.check_output,
            listen=listen,
        )
    except ListenError as exc:
        raise _error(str(exc), "pick another port, or stop the program using it") from None
    except Exception as exc:
        raise _error(f"proxy stopped: {_why(exc, upstream)}") from None


def cmd_mcp_list(args: argparse.Namespace) -> int:
    """``aeon mcp list``: the upstream's tools and how each compares with its pin."""
    conn, mcp = _connect(args, _pins(args))
    try:
        rows = _status_rows(mcp)
    finally:
        mcp.close()
        conn.close()
    if args.json:
        print(json.dumps({"server": args.server, "tools": rows}, indent=2))
    else:
        for r in rows:
            print(f"{r['status']:<9} {r['tool']}")
        print(f"{len(rows)} tools", file=sys.stderr)
    return 0


def _changes(mcp: Any) -> list[Any]:
    return [c for c in mcp.pins.diff() if c.server == mcp.server]


_FIELDS = ("title", "description", "annotations", "inputSchema", "outputSchema")


def _field_text(value: Any) -> str:
    if value is None:
        return "(none)"
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return show_text(text)


def _print_change(change: Any, out: Any = None) -> None:
    """Every field a pin covers: in full for a new tool, old and new for a changed one."""
    out = out or sys.stdout
    fields = ", ".join(change.changed) if change.changed else "new tool"
    print(f"== {change.tool}: {change.kind} ({fields})", file=out)
    new = change.new.definition
    old = change.old.definition if change.old is not None else None
    for key in _FIELDS:
        if old is None:
            if new.get(key) is not None:
                print(f"{key}: {_field_text(new.get(key))}", file=out)
        elif old.get(key) != new.get(key) or key in change.changed:
            print(f"{key} (pinned): {_field_text(old.get(key))}", file=out)
            print(f"{key} (now):    {_field_text(new.get(key))}", file=out)
    print(file=out)


def cmd_mcp_diff(args: argparse.Namespace) -> int:
    """``aeon mcp diff``: what changed in the upstream since it was pinned. Exit 1 if any."""
    conn, mcp = _connect(args, _pins(args))
    try:
        changes = _changes(mcp)
    finally:
        mcp.close()
        conn.close()
    if args.json:
        print(json.dumps([c.to_dict() for c in changes], indent=2))
    else:
        for c in changes:
            _print_change(c)
        print(f"{len(changes)} tools differ from the lock file", file=sys.stderr)
    return 1 if changes else 0


def _approvable(args: argparse.Namespace, pins: Any) -> tuple[list[Any], list[Any]]:
    """What ``approve`` will show: the changes, and the pins nobody reviewed yet.

    An unreviewed pin counts only while the server still lists the same definition.
    ``--tool`` keeps only the named tools.
    """
    conn, mcp = _connect(args, pins)
    try:
        changes = [c for c in _changes(mcp) if not args.tools or c.tool in args.tools]
        listed = {r["tool"] for r in _status_rows(mcp) if r["status"] == "ok"}
    finally:
        mcp.close()
        conn.close()
    unreviewed = [
        p
        for p in pins.unreviewed(args.server)
        if p.tool in listed and (not args.tools or p.tool in args.tools)
    ]
    found = {c.tool for c in changes} | {p.tool for p in unreviewed}
    missing = sorted(set(args.tools or ()) - found)
    if missing:
        raise _error(
            f"no change to approve for: {', '.join(missing)}",
            "run aeon mcp diff to see which tools differ from the lock file",
        )
    return changes, unreviewed


def _accept(pins: Any, server: str, changes: list[Any], unreviewed: list[Any]) -> None:
    """Pin the shown changes and mark the shown first-sight pins as reviewed."""
    if changes:
        pins.approve(server, [c.tool for c in changes])
    if unreviewed:
        pins.review(server, [p.tool for p in unreviewed])


def _print_unreviewed(pin: Any, out: Any) -> None:
    print(f"== {show_text(pin.tool)}: pinned at first sight, not reviewed", file=out)
    for key in _FIELDS:
        if pin.definition.get(key) is not None:
            print(f"{key}: {_field_text(pin.definition.get(key))}", file=out)
    print(file=out)


def _confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_mcp_approve(args: argparse.Namespace) -> int:
    """``aeon mcp approve``: show each change in full, ask, and pin what you accept."""
    if not sys.stdin.isatty():
        raise _error(
            "approve asks a person: run it in a terminal",
            "an approval is an operator action and is never taken from a pipe or a script",
        )
    pins = _pins(args)
    changes, unreviewed = _approvable(args, pins)

    def done(pinned: list[str], reviewed: list[str], code: int) -> int:
        if args.json:
            doc = {"server": args.server, "lock": str(pins.path)}
            print(json.dumps({**doc, "pinned": pinned, "reviewed": reviewed}))
        elif pinned or reviewed:
            print(f"pinned {len(pinned)}, marked {len(reviewed)} reviewed in {pins.path}")
        else:
            print("nothing pinned")
        return code

    if not changes and not unreviewed:
        return done([], [], 0)
    out = sys.stderr if args.json else sys.stdout  # stdout carries only the JSON
    for c in changes:
        _print_change(c, out)
    for p in unreviewed:
        _print_unreviewed(p, out)
    count = len(changes) + len(unreviewed)
    if not _confirm(f"pin these {count} tools of {args.server!r}? [y/N] "):
        return done([], [], 1)
    _accept(pins, args.server, changes, unreviewed)
    try:
        pins.save()
    except OSError as exc:
        raise _error(f"could not write {pins.path}: {exc}") from None
    return done(sorted(c.tool for c in changes), sorted(p.tool for p in unreviewed), 0)


def cmd_mcp_status(args: argparse.Namespace) -> int:
    """``aeon mcp status``: what the lock file holds, without starting any server."""
    pins = _pins(args, must_exist=True)
    rows = [
        {
            "server": p.server,
            "tool": p.tool,
            "desc_sha256": p.desc_sha256,
            "schema_sha256": p.schema_sha256,
            "reviewed": p.reviewed,
        }
        for p in pins.pins()
    ]
    invalid = [{"server": s, "tool": t} for s, t in pins.invalid]
    if args.json:
        print(json.dumps({"lock": str(pins.path), "pins": rows, "invalid": invalid}, indent=2))
    else:
        for r in rows:
            note = "" if r["reviewed"] else "  not reviewed (pinned at first sight)"
            digests = f"{r['desc_sha256'][:12]} {r['schema_sha256'][:12]}"
            print(f"{r['server']}/{r['tool']}  {digests}{note}")
        for i in invalid:
            print(f"{i['server']}/{i['tool']}  INVALID (digests do not match the definition)")
        waiting = sum(1 for r in rows if not r["reviewed"])
        print(
            f"{len(rows)} pins ({waiting} not reviewed), {len(invalid)} invalid in {pins.path}",
            file=sys.stderr,
        )
    return 1 if invalid else 0


def add_parser(sub: Any, add: Callable[..., argparse.ArgumentParser]) -> None:
    """Register ``aeon mcp`` on the top-level subparsers."""
    help_text = "gate the tools of a third-party MCP server (extra: mcp)"
    description = (
        help_text + ". Not the same as `aeon runtime mcp` (the gate as an MCP server) or "
        "`aeon docs mcp` (the docs as an MCP server)."
    )
    mc = sub.add_parser("mcp", help=help_text, description=description)
    mcs = mc.add_subparsers(dest="sub", metavar="<subcommand>", required=True)

    def common(sp: argparse.ArgumentParser, *, upstream: bool = True) -> None:
        sp.add_argument("--lock", default=DEFAULT_LOCK, help=f"lock file (default: {DEFAULT_LOCK})")
        if not upstream:
            return
        sp.add_argument("--server", required=True, help="a label for the server, e.g. files")
        sp.add_argument(
            "--env",
            action="append",
            metavar="NAME",
            help="pass this environment variable to the server (repeatable); "
            "only a few safe ones are passed otherwise",
        )
        sp.add_argument(
            "--url",
            help="reach the server over streamable HTTP instead of starting it "
            "(https, or http on the loopback interface)",
        )
        sp.add_argument(
            "--header",
            action="append",
            metavar="NAME=VARIABLE",
            help="with --url: send header NAME with the value of environment variable "
            "VARIABLE (repeatable)",
        )
        sp.add_argument("upstream", nargs=argparse.REMAINDER, help="-- command [args...]")

    sp = add(
        "proxy",
        cmd_mcp_proxy,
        "serve the server's tools over stdio or HTTP, every call gated "
        "(--json: ready line on stderr)",
        mcs,
    )
    sp.add_argument("--policy", choices=["record", "lock"], default="record", help="pin policy")
    sp.add_argument("--mode", choices=["shadow", "enforce"], help="override the configured mode")
    sp.add_argument("--allow", action="append", metavar="TOOL", help="expose only these tools")
    sp.add_argument("--deny", action="append", metavar="TOOL", help="never expose these tools")
    sp.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        metavar="SECONDS",
        help="limit for starting the server and for each tool call (default: 30)",
    )
    sp.add_argument(
        "--check-args",
        choices=["alert", "limit", "block"],
        metavar="LEVEL",
        help="check each call's arguments against the tool's input schema at this level "
        "(alert, limit or block; default: off)",
    )
    sp.add_argument(
        "--check-output",
        action="store_true",
        help="record results whose structured content does not fit the tool's output schema",
    )
    sp.add_argument(
        "--listen",
        metavar="[HOST:]PORT",
        help="serve clients over HTTP at http://HOST:PORT/mcp instead of stdio "
        "(loopback only; HOST defaults to 127.0.0.1)",
    )
    sp.add_argument(
        "--listen-token",
        metavar="VARIABLE",
        help="with --listen: the environment variable that holds the bearer token "
        "clients must send",
    )
    common(sp)
    sp = add(
        "list", cmd_mcp_list, "list the server's tools and compare them with the lock file", mcs
    )
    common(sp)
    sp = add("diff", cmd_mcp_diff, "show what changed since the tools were pinned", mcs)
    common(sp)
    sp = add(
        "approve",
        cmd_mcp_approve,
        "review changes in a terminal and pin them",
        mcs,
    )
    sp.add_argument("--tool", dest="tools", action="append", metavar="TOOL", help="only this tool")
    common(sp)
    sp = add("status", cmd_mcp_status, "show the pins in the lock file", mcs)
    common(sp, upstream=False)
