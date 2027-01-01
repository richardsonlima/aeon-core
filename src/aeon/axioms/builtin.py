"""Ready-made axiom factories. Each returns an :class:`AxiomSpec` to pass to a Gate.

Where a rule takes several names, a single string is one name.

They are deliberately simple and syntactic: they look at tool names and argument
values, never at the meaning of free text (see docs/known-limits.md).
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from aeon.axioms._gate import AxiomSpec
from aeon.axioms._types import Action, Level, Violation, name_set


def deny_tools(
    tools: Iterable[str],
    *,
    unless_approved: bool = True,
    level: Level | str = Level.BLOCK,
    name: str = "deny_tools",
) -> AxiomSpec:
    """Object to the listed tools. With ``unless_approved``, an approved action passes."""
    denied = name_set(tools)

    def rule(action: Action) -> bool | str:
        if action.tool not in denied:
            return True
        if unless_approved and action.approved:
            return True
        return f"tool {action.tool!r} is on the deny list"

    return AxiomSpec(name, rule, Level.parse(level), description="deny listed tools")


def allow_tools(
    tools: Iterable[str], *, level: Level | str = Level.BLOCK, name: str = "allow_tools"
) -> AxiomSpec:
    """Object to any tool that is not on the allow list."""
    allowed = name_set(tools)

    def rule(action: Action) -> bool | str:
        return action.tool in allowed or f"tool {action.tool!r} is not on the allow list"

    return AxiomSpec(name, rule, Level.parse(level), description="allow listed tools only")


def rate_limit(
    max_calls: int,
    per_seconds: float,
    *,
    tools: Iterable[str] | None = None,
    level: Level | str = Level.LIMIT,
    name: str = "rate_limit",
    clock: object = None,
) -> AxiomSpec:
    """Object once an agent exceeds ``max_calls`` within a sliding window.

    Counts decisions, not executions, so a denied call still counts. ``clock`` is a
    zero-argument callable returning seconds (monotonic by default), for tests.
    """
    now = clock if callable(clock) else time.monotonic
    windows: dict[str, deque[float]] = {}
    lock = threading.Lock()

    def rule(action: Action) -> bool | Violation:
        t = float(now())
        with lock:
            q = windows.setdefault(action.agent, deque())
            while q and t - q[0] > per_seconds:
                q.popleft()
            q.append(t)
            n = len(q)
        if n > max_calls:
            return Violation(f"{n} calls in {per_seconds:g}s exceeds {max_calls}")
        return True

    only = name_set(tools) if tools is not None else None
    hard = Level.parse(level)
    # its counters make each one unique, so what it was made with tells two of them apart
    made_with = (max_calls, per_seconds, hard.name, sorted(only) if only is not None else None)
    return AxiomSpec(
        name,
        rule,
        hard,
        tools=only,
        description="rate limit per agent",
        origin=f"rate_limit{made_with}:{id(now)}",
    )


def deny_arg_pattern(
    pattern: str,
    *,
    args: Iterable[str] | None = None,
    tools: Iterable[str] | None = None,
    level: Level | str = Level.BLOCK,
    name: str = "deny_arg_pattern",
) -> AxiomSpec:
    """Object when a string in the arguments matches ``pattern`` (a Python regex).

    Strings, paths and bytes are searched at any depth of lists and mappings, keys
    included. ``args`` limits the search to those arguments, with all they hold. Each
    string is searched on its own: ``rm -rf`` does not match ``["rm", "-rf"]``.
    """
    rx = re.compile(pattern)
    only = name_set(args) if args is not None else None

    def rule(action: Action) -> bool | str:
        for key, value in action.args.items():
            if only is not None and key not in only:
                continue
            if any(rx.search(text) for text in _strings(value)):
                return f"argument {key!r} matches {pattern!r}"
        return True

    return AxiomSpec(
        name,
        rule,
        Level.parse(level),
        tools=name_set(tools) if tools is not None else None,
        description=f"deny arguments matching {pattern}",
    )


def require_approval(tools: Iterable[str], *, name: str = "require_approval") -> AxiomSpec:
    """LIMIT the listed tools: they run only when the action is approved."""
    needed = name_set(tools)

    def rule(action: Action) -> bool | str:
        return action.approved or f"tool {action.tool!r} requires approval"

    return AxiomSpec(name, rule, Level.LIMIT, tools=needed, description="require approval")


MAX_SCANNED_STRINGS = 1024
"""How many strings :func:`protect_paths` looks at per action; more is a violation."""


def _strings(value: Any) -> Iterator[str]:
    """Strings, paths and bytes in ``value``, with mapping keys, at any depth."""
    todo = [value]
    seen: dict[int, Any] = {}  # keeps each container alive, so its id stays its own
    while todo:
        item = todo.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, os.PathLike):
            yield str(os.fspath(item))
        elif isinstance(item, (bytes, bytearray)):
            yield bytes(item).decode("utf-8", "surrogateescape")
        elif isinstance(item, (Mapping, list, tuple, set, frozenset)) and id(item) not in seen:
            seen[id(item)] = item
            if isinstance(item, Mapping):
                todo.extend(item.keys())
                todo.extend(item.values())
            else:
                todo.extend(item)


def _fold(path: str) -> str:
    return os.path.normcase(path).casefold()


def _same_file(text: str, targets: list[Path]) -> bool:
    """Whether ``text``, read as a path, is one of ``targets`` (any case, links resolved)."""
    if len(text) > 4096 or "\0" in text or not any(c in text for c in "/\\~"):
        return False
    try:
        candidate = Path(text).expanduser().resolve()
        if any(_fold(str(candidate)) == _fold(str(t)) for t in targets):
            return True
        return candidate.exists() and any(
            t.exists() and os.path.samefile(candidate, t) for t in targets
        )
    except (OSError, RuntimeError, ValueError):
        return False


def protect_paths(
    paths: Iterable[str | os.PathLike[str]],
    *,
    level: Level | str = Level.BLOCK,
    name: str = "protect_paths",
) -> AxiomSpec:
    """Object to any action whose arguments name one of ``paths``.

    Arguments are scanned as text: strings, paths and bytes, also inside lists and
    mappings (keys included) at any depth. One matches when it contains the
    file's name in any letter case (names of at least 6 characters, so
    ``cat .aeon/audit.key`` in a shell command matches), or when it is a path with a
    separator that resolves to the same file, through links and in any case. An action
    with more than 1024 strings to scan is a violation. Approval does not lift it.

    It is syntactic: a tool that builds the path itself, a bare name of a link to the
    file, or a command that spells the name another way is not caught. Paths are
    resolved when the rule is built, so pass absolute paths if the process changes its
    working directory. Meant for files the agent must never read, such as the audit key.
    """
    listed = [paths] if isinstance(paths, (str, os.PathLike)) else paths
    targets = [Path(p).expanduser().resolve() for p in listed]
    names = [t.name.casefold() for t in targets if len(t.name) >= 6]

    def rule(action: Action) -> bool | str:
        scanned = 0
        for key, value in action.args.items():
            for text in _strings(value):
                scanned += 1
                if scanned > MAX_SCANNED_STRINGS:
                    return f"more than {MAX_SCANNED_STRINGS} argument strings to check"
                folded = text.casefold()
                if any(n in folded for n in names) or _same_file(text, targets):
                    return f"argument {str(key)!r} names a protected file"
        return True

    return AxiomSpec(name, rule, Level.parse(level), description="protect listed files")


__all__ = [
    "allow_tools",
    "deny_arg_pattern",
    "deny_tools",
    "protect_paths",
    "provenance_guard",
    "rate_limit",
    "require_approval",
    "schema_check",
]


def _short_sources(sources: tuple[str, ...]) -> str:
    """Source labels for a finding: a safe alphabet only, so no free text gets through."""
    shown = ", ".join(re.sub(r"[^A-Za-z0-9_.:/()-]", "?", s[:80]) for s in sources[:3])
    return shown + (f" and {len(sources) - 3} more" if len(sources) > 3 else "")


def _short_names(names: tuple[str, ...]) -> str:
    """Argument names for a finding. The model chooses them, so only identifiers show."""
    ok = tuple(n if n.isidentifier() and len(n) <= 40 else "(unnamed)" for n in names)
    return _short_sources(ok)


def provenance_guard(
    sensitive: Iterable[str] = (),
    *,
    on_context: Level | str = Level.ALERT,
    on_sensitive: Level | str = Level.LIMIT,
    on_value: Level | str | None = None,
    same_origin_ok: bool = True,
    name: str = "provenance_guard",
) -> AxiomSpec:
    """Object to an action taken after untrusted content entered the run.

    Reads the :class:`~aeon.provenance.Ledger` of the run (see :mod:`aeon.provenance`).
    With no ledger in the context, or nothing untrusted in it, the rule passes.

    Args:
        sensitive: Tools that act on the world or send data out (``send_email``,
            ``http_post``). A call to one of them after untrusted content gets
            ``on_sensitive`` (``LIMIT`` by default: it waits for a human). An approved
            call gets ``on_context`` instead, unless ``on_sensitive`` is ``BLOCK``.
        on_context: The level for every other action of a tainted run (``ALERT``).
        on_sensitive: The level for a sensitive tool.
        on_value: The level for a sensitive tool when one of its arguments repeats a piece
            of the untrusted content (:meth:`aeon.provenance.Ledger.match`). The higher of
            this and ``on_sensitive`` applies, so ``on_sensitive="ALERT",
            on_value="LIMIT"`` holds only the calls whose arguments match; a value the
            model rewrote is then alerted, not held. Findings also name the matching
            arguments, for every tool. ``None`` (the default) compares nothing.
        same_origin_ok: A call to a tool of the MCP server that produced all of the
            untrusted content is not flagged (for example a page cursor sent back). A
            sensitive tool is flagged even then.
        name: The axiom's name in findings.
    """
    from aeon.provenance import current_ledger

    sens = name_set(sensitive)
    ctx_level, sens_level = Level.parse(on_context), Level.parse(on_sensitive)
    value_level = Level.parse(on_value) if on_value is not None else None
    if Level.GO in (ctx_level, sens_level, value_level):
        raise ValueError("levels must be ALERT, LIMIT or BLOCK")
    if value_level is not None and not sens:
        raise ValueError("on_value needs the list of sensitive tools it applies to")

    def rule(action: Action) -> bool | Violation:
        ledger = current_ledger()
        if ledger is None:
            return True
        sensitive_call = action.tool in sens
        origin = None
        server = action.context.get("mcp_server")
        if same_origin_ok and not sensitive_call and action.boundary == "mcp":
            origin = f"mcp:{server}" if isinstance(server, str) else None
        taint = ledger.taint(except_origin=origin)
        if not taint.context:
            return True
        reason = (
            f"untrusted content from {_short_sources(taint.sources)} entered this run "
            "before this call"
        )
        call_level = sens_level
        if value_level is not None:
            match = ledger.match(action.args, except_origin=origin)
            if match.args:
                call_level = max(sens_level, value_level)
                reason += (
                    f"; arguments that repeat it: {_short_names(match.args)} "
                    f"(from {_short_sources(match.sources)})"
                )
        level = ctx_level
        if sensitive_call:  # an approval answers a LIMIT, never a BLOCK
            approved = action.approved and call_level is Level.LIMIT
            level = ctx_level if approved else call_level
        return Violation(reason, level)

    return AxiomSpec(
        name,
        rule,
        ctx_level,
        description="flag actions taken after untrusted content entered the run",
    )


def schema_check(
    schemas: Mapping[str, Any] | Callable[[str], Any],
    *,
    level: Level | str = Level.LIMIT,
    extra_level: Level | str | None = Level.ALERT,
    name: str = "schema_check",
) -> AxiomSpec:
    """Object to arguments that do not fit the tool's declared JSON Schema.

    ``schemas`` maps a tool name to its input schema, or is a function that returns the
    schema of a tool (``None`` for a tool it does not know). A tool with no schema
    passes. The check covers the keywords listed in :mod:`aeon._schema`; others, such
    as ``pattern`` and ``format``, are not checked.

    It checks the arguments against what the tool declared, so it catches a malformed
    call before it runs. It does not judge whether a well-formed call is a good idea.

    Args:
        schemas: Input schema per tool name, or a lookup function.
        level: Verdict when an argument breaks the schema (wrong type, missing required
            property, value out of range, property the schema forbids).
        extra_level: Verdict when the arguments carry a property the schema does not
            declare and does not forbid; ``None`` lets it pass.
        name: Axiom name in decisions.

    A schema that cannot be checked (cyclic ``$ref``, too deep, over the work budget)
    makes the rule raise, and the gate turns that into BLOCK.
    """
    from aeon._schema import check

    hard = Level.parse(level)
    soft = None if extra_level is None else Level.parse(extra_level)
    if Level.GO in (hard, soft):
        raise ValueError("levels must be ALERT, LIMIT or BLOCK")
    lookup = schemas if callable(schemas) else dict(schemas).get

    def rule(action: Action) -> Violation | None:
        schema = lookup(action.tool)
        if schema is None:
            return None
        # an adapter may add names for the rules; the schema speaks of what was sent
        problems = check(schema, dict(getattr(action.args, "sent", action.args)))
        errors = [p for p in problems if not p.extra]
        extras = [p for p in problems if p.extra]
        shown = errors or (extras if soft is not None else [])
        if not shown:
            return None
        text = "; ".join(str(p) for p in shown[:3])
        more = f" and {len(shown) - 3} more" if len(shown) > 3 else ""
        if errors:
            return Violation(f"arguments break the tool's schema: {text}{more}", hard)
        return Violation(f"arguments outside the tool's schema: {text}{more}", soft)

    return AxiomSpec(name, rule, hard, description="check arguments against the tool's schema")
