"""Checks run by ``aeon doctor``. Each returns a dict with status ok/warn/fail/info."""

from __future__ import annotations

import importlib.util
import itertools
import json
import os
import platform
import re
import sys
import tempfile
import urllib.parse
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from aeon._version import __version__
from aeon.audit.backends import POSTGRES_SCHEMES, BackendError

Check = dict[str, Any]


def _c(name: str, status: str, detail: str, hint: str | None = None) -> Check:
    return {"name": name, "status": status, "detail": detail, "hint": hint}


def check_python() -> Check:
    """Check the interpreter is Python 3.10 or newer."""
    v = sys.version_info
    if v < (3, 10):
        return _c("python", "fail", platform.python_version(), "install Python 3.10 or newer")
    return _c("python", "ok", f"{platform.python_version()} ({sys.executable})")


def check_extras() -> list[Check]:
    """Report which optional extras are installed."""
    out = []
    for extra, mods in (
        ("runtime", ("fastapi", "uvicorn")),
        ("openai", ("openai",)),
        ("anthropic", ("anthropic",)),
        ("langgraph", ("langgraph",)),
    ):
        have = all(importlib.util.find_spec(m) is not None for m in mods)
        out.append(
            _c(
                f"extra:{extra}",
                "info",
                "installed" if have else "not installed",
                None if have else f'pip install "aeon-core[{extra}]" if you need it',
            )
        )
    return out


def _decision_problems(log: Any) -> list[str]:
    """Run the in-memory gate scenarios against ``log`` and describe each failure."""
    from aeon.axioms import Action, AxiomSpec, Gate, Level

    problems: list[str] = []
    deny = AxiomSpec("deny_rm", lambda a: a.tool != "rm", Level.BLOCK)

    def broken(a: Action) -> bool:
        raise RuntimeError("self-test")

    g = Gate([deny], mode="enforce", audit=log)
    if g.decide(Action("ls")).allowed is not True:
        problems.append("a clean action was not allowed")
    if g.decide(Action("rm")).allowed is not False:
        problems.append("BLOCK did not stop the action")
    if g.safe_state("default") is None:
        problems.append("BLOCK did not enter Safe State")
    s = Gate([deny], mode="shadow")
    if not s.decide(Action("rm")).allowed:
        problems.append("shadow mode interfered with an action")
    fc = Gate([AxiomSpec("broken", broken, Level.ALERT)], mode="enforce")
    if fc.decide(Action("ls")).allowed:
        problems.append("a failing axiom did not fail closed in enforce mode")
    ks = Gate(mode="shadow")
    ks.engage_kill_switch("self-test")
    if ks.decide(Action("ls")).allowed:
        problems.append("kill-switch did not block")
    return problems


def gate_self_test() -> Check:
    """Exercise the decision path in memory: block, shadow, fail-closed, kill-switch, chain."""
    from aeon.audit import AuditLog, MemoryBackend, verify_records

    be = MemoryBackend()
    log = AuditLog(be)
    try:
        problems = _decision_problems(log)
        if not log.flush(5):
            problems.append("audit writer did not flush within 5 s")
        if not verify_records(be.entries()).ok:
            problems.append("audit chain did not verify")
    finally:
        log.close()
    if problems:
        return _c(
            "gate self-test",
            "fail",
            "; ".join(problems),
            "this is a bug in aeon; please report it with `aeon doctor --json`",
        )
    return _c(
        "gate self-test",
        "ok",
        "block, Safe State, shadow, fail-closed, kill-switch and audit chain all behave",
    )


def _check_axioms(cfg: Any) -> Check:
    """Check that every configured axiom file loads."""
    from aeon.config import ConfigError, load_axiom_file

    loaded = 0
    for f in cfg.axioms:
        p = Path(f) if Path(f).is_absolute() else cfg.root / f
        try:
            loaded += len(load_axiom_file(p))
        except ConfigError as exc:
            return _c("axioms", "fail", str(exc), "fix the axiom file or the path")
    if cfg.axioms:
        return _c("axioms", "ok", f"{loaded} axiom(s) from {len(cfg.axioms)} file(s)")
    return _c(
        "axioms",
        "warn",
        "no axiom files configured",
        'add `axioms = ["aeon_axioms.py"]` to aeon.toml',
    )


def _check_audit_key(cfg: Any) -> list[Check]:
    """Check the configured audit key file loads; say so when the log has no key."""
    from aeon.audit import key_id, load_key

    path = cfg.audit_key_path()
    if path is None:
        hint = "set [aeon.audit] key_file (see `aeon audit keygen`) to seal records with a MAC"
        if cfg.audit_require_key:
            return [_c("audit key", "fail", "require_key is set but no key_file", hint)]
        return [_c("audit key", "warn", "no audit key: records are hash-chained only", hint)]
    try:
        kid = key_id(load_key(path))
        loose = os.name == "posix" and path.stat().st_mode & 0o077
    except (OSError, ValueError) as exc:
        return [_c("audit key", "fail", f"cannot load {path}: {exc}", "check key_file")]
    if loose:
        return [
            _c(
                "audit key",
                "warn",
                f"{path} (kid {kid}) can be read by other users",
                f"chmod 600 {path}",
            )
        ]
    return [_c("audit key", "ok", f"{path} (kid {kid})")]


def _check_postgres(loc: str) -> list[Check]:
    """Check that the audit database can be read and its chain verifies. Writes nothing."""
    from aeon.audit import verify

    try:
        r = verify(loc)
    except BackendError as exc:
        fix = "check the URL, the server and PGPASSWORD or ~/.pgpass"
        return [_c("audit storage", "fail", str(exc), fix)]
    storage = _c("audit storage", "ok", f"{loc} (reachable; writing is not tested)")
    return [storage, _chain_check(r)]


def _chain_check(r: Any) -> Check:
    if r.ok and r.macs_unchecked:
        return _c(
            "audit chain",
            "warn",
            f"{r.records} records linked; {r.macs_unchecked} MACs not checked",
            "check them with `aeon audit verify --key-file <key>`",
        )
    if r.ok:
        return _c("audit chain", "ok", f"{r.records} records verified")
    return _c(
        "audit chain",
        "fail",
        f"broken at line {r.first_bad_line}: {r.reason}",
        "inspect with `aeon audit verify`; keep the file as evidence",
    )


def _check_audit(cfg: Any) -> list[Check]:
    """Check audit storage is writable and an existing chain verifies."""
    if not cfg.audit_enabled:
        return [
            _c(
                "audit storage",
                "warn",
                "audit is off",
                "set [aeon.audit] path to keep a verifiable record",
            )
        ]
    checks: list[Check] = []
    loc = cfg.audit_location()
    if loc.startswith(POSTGRES_SCHEMES):
        return [*_check_postgres(loc), *_check_audit_key(cfg)]
    target = Path(loc.removeprefix("sqlite:"))
    parent = target.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=parent, prefix=".aeon-doctor-"):
            pass
        checks.append(_c("audit storage", "ok", f"{loc} (writable)"))
    except OSError as exc:
        checks.append(
            _c(
                "audit storage",
                "fail",
                f"{parent} is not writable: {exc}",
                "fix permissions or point [aeon.audit] path elsewhere",
            )
        )
    checks += _check_audit_key(cfg)
    if target.exists():
        from aeon.audit import verify

        checks.append(_chain_check(verify(loc)))
    return checks


MCP_CONFIGS = (".mcp.json", ".cursor/mcp.json", ".vscode/mcp.json")
"""MCP client configuration files looked for in the project directory."""


def _told_shadow(entry: Mapping[str, Any], args: list[str]) -> bool:
    """Whether the entry itself starts the proxy in shadow mode (``--mode`` wins over the env)."""
    for i, word in enumerate(args):
        if word.startswith("--mode="):
            return word == "--mode=shadow"
        if word == "--mode":
            return args[i + 1 : i + 2] == ["shadow"]
    env = entry.get("env")
    return isinstance(env, Mapping) and str(env.get("AEON_MODE")).strip().lower() == "shadow"


_COMMENT = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.S)
_TRAILING = re.compile(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])', re.S)


def _load_json(path: Path) -> Any:
    """Parse JSON; a small file may also have comments and trailing commas, as editors allow."""
    text = path.read_text(encoding="utf-8-sig")
    try:
        return json.loads(text)
    except ValueError:
        if len(text) > 65_536:
            raise
        for pattern in (_COMMENT, _TRAILING):
            text = pattern.sub(lambda m: m[1] or "", text)
        return json.loads(text)


def _mcp_route(entry: Any) -> str:
    """How a client reaches one configured server.

    ``proxy`` (through ``aeon mcp proxy``), ``shadow`` (the same, but told to run in shadow
    mode, which refuses nothing), ``own`` (a server of aeon itself), ``local``
    (a loopback URL, which may or may not be a proxy) or ``direct``.
    """
    if not isinstance(entry, Mapping):
        return "direct"
    url = entry.get("url") or entry.get("serverUrl")
    if isinstance(url, str):
        try:
            host = urllib.parse.urlsplit(url).hostname
        except ValueError:
            host = None
        return "local" if host in ("127.0.0.1", "localhost", "::1") else "direct"
    args = entry.get("args")
    words = [str(entry.get("command", "")), *(map(str, args) if isinstance(args, list) else ())]
    if "--" in words:  # what follows is the command of the server behind the proxy
        words = words[: words.index("--")]
    for i, word in enumerate(words):
        if re.split(r"[\\/]", word)[-1].lower() in ("aeon", "aeon.exe"):
            rest = words[i + 1 :]
            pairs = list(itertools.pairwise(rest))
            if ("mcp", "proxy") in pairs:
                return "shadow" if _told_shadow(entry, rest) else "proxy"
            if ("docs", "mcp") in pairs or ("runtime", "mcp") in pairs:
                return "own"
            return "direct"
    return "direct"


def _check_mcp_config(path: Path, label: str) -> Check:
    """Say which servers of an MCP client configuration are reached without the proxy.

    Only server names are shown: commands, arguments, URLs, headers and variables may
    hold secrets.
    """
    from aeon.cli.mcp import show_text

    name = f"mcp config {label}"
    try:
        doc = _load_json(path)
        lists = [doc[key] for key in ("mcpServers", "servers") if key in doc]
        items = [item for servers in lists for item in servers.items()]
    except (OSError, ValueError, AttributeError, RecursionError) as exc:
        return _c(name, "warn", f"cannot read it: {type(exc).__name__}", "expected a JSON object")
    if not lists:
        return _c(name, "warn", "no server list found in it", "expected mcpServers or servers")
    routes: dict[str, list[str]] = {}
    for server, entry in items:
        shown = " ".join(show_text(str(server)).split())[:64]
        routes.setdefault(_mcp_route(entry), []).append(shown)
    gated = len(routes.get("proxy", ())) + len(routes.get("shadow", ()))
    parts = [f"{len(items)} server(s)", f"{gated} through aeon mcp proxy"]
    if "shadow" in routes:
        parts.append(f"in shadow mode, nothing is refused: {', '.join(sorted(routes['shadow']))}")
    if "local" in routes:
        parts.append(f"on a loopback URL, not checked: {', '.join(sorted(routes['local']))}")
    if "direct" not in routes:
        return _c(name, "info" if {"local", "shadow"} & set(routes) else "ok", "; ".join(parts))
    parts.append(f"reached without the gate: {', '.join(sorted(routes['direct']))}")
    return _c(
        name,
        "warn",
        "; ".join(parts),
        "start them through `aeon mcp proxy --server NAME -- command` (or --url)",
    )


def _check_mcp_configs(root: Path, extra: Iterable[str]) -> list[Check]:
    """Check the client configurations of the project, plus the files named by the user."""
    found = [(root / rel, rel) for rel in MCP_CONFIGS if (root / rel).is_file()]
    return [
        _check_mcp_config(path, name) for path, name in [*found, *((Path(e), e) for e in extra)]
    ]


def run_doctor(config_path: str | None, *, mcp_configs: Iterable[str] = ()) -> list[Check]:
    """Run every environment check; a bad config is reported without skipping the other checks.

    ``mcp_configs`` names MCP client configuration files to check besides those of the project.
    """
    from aeon.config import ConfigError, load_config

    checks = [check_python(), _c("aeon", "ok", f"{__version__} at {Path(__file__).parents[1]}")]
    try:
        cfg = load_config(Path(config_path) if config_path else None)
    except ConfigError as exc:
        checks.append(_c("config", "fail", str(exc), "fix the file or run `aeon init`"))
        checks.extend(_check_mcp_configs(Path.cwd(), mcp_configs))
        checks.append(gate_self_test())
        checks.extend(check_extras())
        return checks
    if cfg.source:
        checks.append(_c("config", "ok", cfg.source))
    else:
        checks.append(
            _c(
                "config",
                "warn",
                "no aeon.toml found; using defaults",
                "run `aeon init` to create one",
            )
        )
    checks.append(
        _c(
            "mode",
            "info" if cfg.mode == "shadow" else "ok",
            cfg.mode,
            "shadow decides and records but never blocks; switch to enforce once "
            "the audit log looks right"
            if cfg.mode == "shadow"
            else None,
        )
    )

    checks.append(_check_axioms(cfg))
    checks.extend(_check_audit(cfg))
    checks.extend(_check_mcp_configs(cfg.root, mcp_configs))
    checks.append(gate_self_test())
    checks.extend(check_extras())
    if os.environ.get("AEON_TELEMETRY"):
        checks.append(_c("telemetry", "info", "Æon sends no telemetry; AEON_TELEMETRY is ignored"))
    return checks
