"""``GatedMcp``: the gate in front of the tools of a third-party MCP server. Stdlib only."""

from __future__ import annotations

import asyncio
import json
import threading
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from aeon._schema import SchemaError, check, unsupported
from aeon.adapters._common import get
from aeon.adapters.plain import ToolBox
from aeon.axioms import Action, AxiomSpec, Gate, Level, Mode, Violation, default_gate, enforce
from aeon.axioms._origin import running
from aeon.axioms._types import name_set
from aeon.axioms.builtin import schema_check
from aeon.mcp._pins import (
    NAME_RE,
    PinChange,
    PinStore,
    ToolDefinitionError,
    ToolPin,
    _changed_fields,
)
from aeon.provenance import Ledger, current_ledger

__all__ = ["MAX_TOOLS", "GatedMcp", "McpSession"]

MAX_TOOLS = 512
"""The most tools of one server that are exposed; the rest are skipped, by name order."""

_MAX_PAGES = 32
_MAX_RAW_TOOLS = MAX_TOOLS * 4
_EVENT_TEXT = 120


class McpSession(Protocol):
    """What :class:`GatedMcp` needs from a client session: two coroutines.

    The v2 ``mcp.Client`` (snake_case fields) and the v1 ``ClientSession`` (camelCase
    fields) both fit. Nothing from the ``mcp`` package is imported here.
    """

    def list_tools(self) -> Awaitable[Any]:
        """List the tools of the server."""

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Awaitable[Any]:
        """Call one tool."""


def _clean(value: Any, limit: int = _EVENT_TEXT) -> str:
    """Text safe for an audit event: no control characters, bounded length."""
    text = "".join("?" if unicodedata.category(c)[0] == "C" else c for c in str(value))
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _fold(name: str) -> str:
    return unicodedata.normalize("NFKC", name).casefold()


@dataclass
class _Entry:
    server: str
    tool: str
    qualified: str
    pin: ToolPin  # what the last listing showed
    fn: Callable[..., Any] | None = None


class _Bridge:
    """Runs coroutines for the sync path.

    A session belongs to one event loop. If ``refresh`` or an async call ran on a loop that
    is still running in another thread, sync calls go to that loop. Otherwise they go to a
    loop of our own in a dedicated thread, started on first use and stopped by ``stop``.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stopped = False
        self.home: asyncio.AbstractEventLoop | None = None

    def _target(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._stopped:
                raise RuntimeError("this GatedMcp is closed")
            home = self.home
            if home is not None and home.is_running() and not home.is_closed():
                try:
                    here = asyncio.get_running_loop()
                except RuntimeError:
                    here = None
                if here is home:
                    raise RuntimeError(
                        "a sync tool call from the event loop of the session would block it; "
                        "use the async path (acall, or arun)"
                    )
                return home
            if self._loop is None:
                self._start()
            assert self._loop is not None
            return self._loop

    def _start(self) -> None:
        ready = threading.Event()
        box: list[asyncio.AbstractEventLoop] = []

        def main() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            box.append(loop)
            ready.set()
            try:
                loop.run_forever()
            finally:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.close()

        self._thread = threading.Thread(target=main, name="aeon-mcp-bridge", daemon=True)
        self._thread.start()
        ready.wait()
        self._loop = box[0]

    def run(self, coro: Any) -> Any:
        try:
            loop = self._target()
        except BaseException:
            coro.close()
            raise
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except BaseException:  # the loop closed in between
            coro.close()
            raise
        try:
            return future.result()
        except BaseException:
            future.cancel()
            raise

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            loop, thread = self._loop, self._thread
            self._loop = self._thread = None
        if loop is not None and thread is not None:
            loop.call_soon_threadsafe(loop.stop)
            if thread is not threading.current_thread():
                thread.join(timeout=10)


MAX_RESULT_CHARS = 200_000


def _cut(text: str) -> str:
    if len(text) > MAX_RESULT_CHARS:
        return text[:MAX_RESULT_CHARS] + f"\n[cut: the result had {len(text)} characters]"
    return text


def _content_parts(content: Any) -> list[str]:
    parts: list[str] = []
    if not isinstance(content, (list, tuple)):
        return parts
    for item in content:
        text = get(item, "text")
        if not isinstance(text, str):
            resource = get(item, "resource")
            text = get(resource, "text") if resource is not None else None
        if isinstance(text, str):
            parts.append(text)
        else:
            parts.append(f"[{_clean(get(item, 'type', 'unknown'), 32)} content omitted]")
    return parts


def _render(result: Any) -> str:
    """The text the model reads for an upstream result; an error result is text, not a raise."""
    if isinstance(result, str):
        return _cut(result)
    parts = _content_parts(get(result, "content"))
    structured = get(result, "structured_content")
    if structured is None:
        structured = get(result, "structuredContent")
    if structured is not None:
        as_json = json.dumps(structured, ensure_ascii=False, default=str)
        if as_json not in parts:
            parts.append(as_json)
    text = _cut("\n".join(parts))
    if get(result, "is_error") or get(result, "isError"):
        return f"Error: {text or 'the tool reported an error'}"
    return text


class GatedMcp:
    """Puts the gate in front of the tools of a third-party MCP server and pins them.

    ``session`` is any object with the coroutines ``list_tools()`` and
    ``call_tool(name, arguments)``: the v2 ``mcp.Client`` or the v1 ``ClientSession``
    (fields read in snake_case or camelCase). Nothing from the ``mcp`` package is imported.
    The caller opens and closes the session; :meth:`close` only stops what this object
    started.

    Every call goes through the gate before the upstream tool runs, as an
    :class:`~aeon.axioms.Action` named ``<server>__<tool>`` with ``boundary="mcp"``. The
    description and schemas of each tool are pinned (see :class:`~aeon.mcp.PinStore`) and
    compared at every :meth:`refresh`. The model sees the server's description and input
    schema, not a signature.

    Add :meth:`axioms` to the gate: without them the pins are compared and recorded, but no
    verdict follows a drift.

    Args:
        session: The client session of the server.
        server: A label for the server, ``[A-Za-z0-9_.-]{1,64}``, without ``__`` and not
            ending in ``_``, so ``<server>__<tool>`` reads back one way.
        gate: The gate that decides each call. Default: the process gate.
        agent: The agent name the actions carry.
        pins: Where the pins live. Default: a new in-memory store (``self.pins``).
        pin_policy: ``record`` pins a tool at first sight and flags a later change with an
            ALERT; ``lock`` pins nothing: a tool without a pin, or whose digest differs,
            gets a finding at the level given to :meth:`axioms`. ``record`` detects a
            change and never stops the call; use ``lock`` with an enforcing gate for that.
        allow: Tool names to expose (the server's name for each, or the qualified name).
            ``None`` exposes every valid tool.
        deny: Tool names never exposed. Wins over ``allow``.
        prefix: Name the tools ``<server>__<tool>`` (default) or by the tool's own name.
        trust: ``untrusted`` (default) records every result of this server in the
            run's :class:`~aeon.provenance.Ledger`, when one is tracking, so that
            :func:`~aeon.axioms.builtin.provenance_guard` can flag what the run does
            next. ``trusted`` records nothing.

    Raises:
        ValueError: ``server`` is not a valid label, or an option is unknown.
    """

    def __init__(
        self,
        session: McpSession,
        *,
        server: str,
        gate: Gate | None = None,
        agent: str = "default",
        pins: PinStore | None = None,
        pin_policy: Literal["record", "lock"] = "record",
        allow: Iterable[str] | None = None,
        deny: Iterable[str] = (),
        prefix: bool = True,
        trust: Literal["untrusted", "trusted"] = "untrusted",
        check_output: bool = False,
    ) -> None:
        if not NAME_RE.fullmatch(server) or "__" in server or server.endswith("_"):
            raise ValueError(
                f"invalid server label {server!r}: use 1 to 64 of [A-Za-z0-9_.-], "
                "without '__' and not ending in '_'"
            )
        if pin_policy not in ("record", "lock"):
            raise ValueError(f"unknown pin_policy {pin_policy!r}; expected 'record' or 'lock'")
        if trust not in ("untrusted", "trusted"):
            raise ValueError(f"unknown trust {trust!r}; expected 'untrusted' or 'trusted'")
        self.session: Any = session
        self.server = server
        self.gate = gate
        self.agent = agent
        self.pins = pins if pins is not None else PinStore()
        self.pin_policy = pin_policy
        self.allow = name_set(allow) if allow is not None else None
        self.deny = name_set(deny)
        self.prefix = prefix
        self.trust = trust
        self.check_output = check_output
        self._entries: dict[tuple[str, str], _Entry] = {}
        self._by_name: dict[str, _Entry] = {}
        self._handed: set[str] = set()  # qualified names ever handed out as functions
        self._announced: dict[tuple[str, str], tuple[str, tuple[str, str]]] = {}
        self._partial: dict[str, str] = {}  # tool -> schema digest already announced
        self._bridge = _Bridge()
        self._closed = False
        self._lock = threading.Lock()
        self._sync_call = enforce(
            self._sync_upstream, gate=gate, agent=agent, to_action=self._to_action
        )
        self._async_call = enforce(
            self._async_upstream, gate=gate, agent=agent, to_action=self._to_action
        )

    # -- events ---------------------------------------------------------------------------

    def _gate(self) -> Gate:
        return self.gate if self.gate is not None else default_gate()

    def _emit(self, kind: str, data: Mapping[str, Any]) -> None:
        """Write an ``mcp.*`` event. Text is cleaned; argument values never come here."""
        safe = {k: (_clean(v) if isinstance(v, str) else v) for k, v in data.items()}
        self._gate().emit(kind, {"server": _clean(self.server), **safe})

    def _reject(self, tool: Any, reason: str, detail: str = "") -> None:
        name = _clean(tool, 64) if isinstance(tool, str) else None
        self._emit("mcp.tool_rejected", {"tool": name, "reason": reason, "detail": detail})

    # -- listing and pins -----------------------------------------------------------------

    def _qualified(self, tool: str) -> str:
        return f"{self.server}__{tool}" if self.prefix else tool

    def _exposed(self, tool: str) -> bool:
        names = {tool, self._qualified(tool)}
        if names & self.deny:
            return False
        return self.allow is None or bool(names & self.allow)

    async def _list_all(self) -> tuple[list[Any], bool]:
        tools: list[Any] = []
        cursor: str | None = None
        seen: set[str] = set()
        truncated = False
        for _ in range(_MAX_PAGES):
            res = await (
                self.session.list_tools()
                if cursor is None
                else self.session.list_tools(cursor=cursor)
            )
            page = res if isinstance(res, (list, tuple)) else get(res, "tools")
            if not isinstance(page, (list, tuple)):
                raise TypeError("list_tools() returned no 'tools' list")
            tools.extend(page)
            if len(tools) > _MAX_RAW_TOOLS:
                tools, truncated = tools[:_MAX_RAW_TOOLS], True
                break
            nxt = None if isinstance(res, (list, tuple)) else get(res, "next_cursor")
            if nxt is None and not isinstance(res, (list, tuple)):
                nxt = get(res, "nextCursor")
            if not isinstance(nxt, str) or not nxt or nxt in seen:
                break
            seen.add(nxt)
            cursor = nxt
        return tools, truncated

    async def refresh(self) -> list[PinChange]:
        """List the tools, compare each with its pin, and emit the events.

        A tool that is invalid, collides with another after Unicode folding, or is over a
        size limit is skipped with an ``mcp.tool_rejected`` event. With ``pin_policy="record"``
        a new tool is pinned (``mcp.pin``); a changed one is flagged (``mcp.pin_drift``)
        and keeps its old pin until :meth:`PinStore.approve`. With ``"lock"`` nothing is
        pinned and a tool without a pin is flagged too. Pins are kept in memory; call
        ``pins.save()`` to write them.

        Returns:
            The tools that are new, changed or unpinned in this listing.

        Raises:
            RuntimeError: The object is closed.
        """
        if self._closed:
            raise RuntimeError("this GatedMcp is closed")
        self._bridge.home = asyncio.get_running_loop()
        raw, truncated = await self._list_all()
        if truncated:
            self._emit("mcp.tool_rejected", {"tool": None, "reason": "too_many_tools"})

        candidates, rejected = self._collect(raw)
        ordered = sorted(candidates)
        if len(ordered) > MAX_TOOLS:
            self._emit(
                "mcp.tool_rejected",
                {"tool": None, "reason": "too_many_tools", "detail": str(len(ordered))},
            )
            rejected += len(ordered) - MAX_TOOLS
            ordered = ordered[:MAX_TOOLS]

        changes: list[PinChange] = []
        entries: dict[tuple[str, str], _Entry] = {}
        for name in ordered:
            pin = candidates[name]
            change = self._compare(name, pin)
            if change is not None:
                changes.append(change)
            entry = _Entry(self.server, name, self._qualified(name), pin)
            entry.fn = self._build_function(entry)
            entries[(self.server, name)] = entry
            self._announce_partial(pin)
        with self._lock:
            self._entries = entries
            self._by_name = {e.qualified: e for e in entries.values()}
            self._handed.update(self._by_name)
        self._emit(
            "mcp.refresh",
            {
                "tools": len(entries),
                "new": sum(c.kind == "pinned" for c in changes),
                "drift": sum(c.kind == "drift" for c in changes),
                "unpinned": sum(c.kind == "unpinned" for c in changes),
                "rejected": rejected,
                "policy": self.pin_policy,
            },
        )
        return changes

    def _announce_partial(self, pin: ToolPin) -> None:
        """Say once per schema which of its keywords the schema check does not check."""
        if self._partial.get(pin.tool) == pin.schema_sha256:
            return
        self._partial[pin.tool] = pin.schema_sha256
        skipped = unsupported(pin.definition.get("inputSchema"))
        if skipped:
            keywords = [_clean(k, 40) for k in skipped[:20]]
            self._emit("mcp.schema_partial", {"tool": pin.tool, "unchecked": keywords})

    def _collect(self, raw: list[Any]) -> tuple[dict[str, ToolPin], int]:
        """Valid, exposed tools of a listing by name, and how many were rejected."""
        candidates: dict[str, ToolPin] = {}
        folded: dict[str, list[str]] = {}
        rejected = 0
        for item in raw:
            name = get(item, "name")
            if not isinstance(name, str) or not NAME_RE.fullmatch(name):
                self._reject(name, "invalid_name")
                rejected += 1
                continue
            if not self._exposed(name):
                continue
            try:
                pin = ToolPin.from_tool(self.server, item)
            except ToolDefinitionError as exc:
                self._reject(name, exc.code, str(exc))
                rejected += 1
                continue
            folded.setdefault(_fold(self._qualified(name)), []).append(name)
            candidates.setdefault(name, pin)
        for names in folded.values():
            if len(names) > 1:  # two tools that read the same: expose neither
                for name in names:
                    self._reject(name, "name_collision")
                    candidates.pop(name, None)
                    rejected += 1
        return candidates, rejected

    def _compare(self, name: str, pin: ToolPin) -> PinChange | None:
        """Compare one listed tool with its pin, record or note it, and announce a change."""
        key = (self.server, name)
        current = self.pins.get(self.server, name)
        change: PinChange | None = None
        invalid = key in self.pins.invalid
        if current is None:
            if self.pin_policy == "record" and not invalid:
                self.pins.pin(pin)
                change = PinChange(self.server, name, "pinned", (), None, pin)
            else:
                self.pins.observe(pin)
                change = PinChange(self.server, name, "unpinned", (), None, pin)
        else:
            self.pins.observe(pin)
            if current.digests != pin.digests:
                fields = _changed_fields(current, pin)
                change = PinChange(self.server, name, "drift", fields, current, pin)
        if change is None:
            self._announced.pop(key, None)
            return None
        mark = (change.kind, pin.digests)
        if self._announced.get(key) != mark:  # once per distinct state, not once per listing
            self._announced[key] = mark
            kind = {"pinned": "mcp.pin", "unpinned": "mcp.unpinned"}.get(
                change.kind, "mcp.pin_drift"
            )
            data = {"tool": name, "change": change.kind, **_event_digests(change)}
            if invalid and change.kind == "unpinned":
                data["reason"] = "invalid_pin"
            self._emit(kind, data)
        return change

    def _status(self, entry: _Entry) -> Literal["ok", "drift", "unpinned"]:
        """The tool as last listed against the pin now in the store (so ``approve`` counts)."""
        pinned = self.pins.get(entry.server, entry.tool)
        if pinned is None:
            return "unpinned"
        return "ok" if pinned.digests == entry.pin.digests else "drift"

    # -- the tools ------------------------------------------------------------------------

    def _build_function(self, entry: _Entry) -> Callable[..., Any]:
        definition = entry.pin.definition
        description = definition.get("description") or ""
        parameters = definition.get("inputSchema") or {"type": "object", "properties": {}}

        def call(**arguments: Any) -> Any:
            return self._sync_call(entry, arguments)

        async def acall(**arguments: Any) -> Any:
            return await self._async_call(entry, arguments)

        call.__name__ = call.__qualname__ = entry.qualified
        acall.__name__ = acall.__qualname__ = entry.qualified
        call.__doc__ = acall.__doc__ = description
        call.aeon_async = acall  # type: ignore[attr-defined]
        call._aeon_boundary = "mcp"  # type: ignore[attr-defined]  # read by ToolBox
        call._aeon_context = {"mcp_server": self.server}  # type: ignore[attr-defined]
        # the model reads the server's full description and input schema, not a signature:
        # see parameters_schema and description in aeon.adapters._common
        call._aeon_schema = {  # type: ignore[attr-defined]
            "description": description,
            "parameters": parameters,
        }
        return call

    def tools(self) -> list[Callable[..., Any]]:
        """One function per exposed tool, named ``<server>__<tool>``, in tool name order.

        With ``pin_policy="lock"`` and the gate in enforce mode, a tool that is unpinned or
        drifted is left out. In shadow mode it stays and the gate only records it.
        """
        hide = self.pin_policy == "lock" and self._gate().mode is Mode.ENFORCE
        with self._lock:
            entries = list(self._entries.values())
        return [
            e.fn for e in entries if e.fn is not None and not (hide and self._status(e) != "ok")
        ]

    def toolbox(self) -> ToolBox:
        """A :class:`~aeon.adapters.ToolBox` of :meth:`tools`, on this gate and agent."""
        box = ToolBox(gate=self.gate, agent=self.agent)
        for fn in self.tools():
            box.add(fn.__name__, fn)
        return box

    def _to_action(self, a: tuple[Any, ...], kw: dict[str, Any]) -> Action:
        entry: _Entry = a[0]
        arguments: Mapping[str, Any] = a[1]
        current = running()
        # the outer decision of this same call, made by an Agent or a ToolBox whose agent
        # name can differ from this wrapper's
        approved = (
            current is not None
            and current[0].approved
            and current[0].tool == entry.qualified
            and current[0].boundary == "mcp"
            and dict(current[0].args) == dict(arguments)
        )
        return Action(
            tool=entry.qualified,
            args=dict(arguments),
            agent=self.agent,
            approved=approved,
            boundary="mcp",
            context={"mcp_server": self.server, "mcp_tool": entry.tool, "mcp_trust": self.trust},
        )

    def _provenance(self) -> tuple[Ledger | None, str | None]:
        """The caller's ledger and decision, read on the caller's thread before the call."""
        if self.trust != "untrusted":
            return None, None
        current = running()
        return current_ledger(), current[1] if current is not None else None

    async def _upstream(
        self,
        entry: _Entry,
        arguments: Mapping[str, Any],
        provenance: tuple[Ledger | None, str | None] = (None, None),
    ) -> str:
        if self._closed:
            raise RuntimeError("this GatedMcp is closed")
        with self._lock:
            listed = (entry.server, entry.tool) in self._entries
        if not listed:  # dropped or rejected by a later listing: never call it
            return f"Error: mcp tool {entry.qualified} is no longer offered by the server"
        # the upstream name is the one the server listed, never text from the model
        ledger, decision_id = provenance
        text = ""
        try:
            result = await self.session.call_tool(entry.tool, dict(arguments))
            self._check_result(entry, result)
            text = _render(result)  # an error result is text the model reads, too
        except Exception as exc:  # and so is the text of a raised error
            text = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            if ledger is not None:  # recorded even when the call failed or was cancelled
                ledger.add_untrusted(
                    text,
                    source=f"mcp:{self.server}/{entry.tool}",
                    origin=f"mcp:{self.server}",
                    action_id=decision_id,
                )
        return text

    def check_result(self, tool: str, result: Any) -> None:
        """Record a result whose structured content does not fit the tool's output schema.

        Only with ``check_output``: it writes ``mcp.output_mismatch``. The call has
        already run, so this is information for the audit log, not a verdict, and it never
        raises. A result marked as an error, without structured content, or of a tool with
        no output schema is not checked. Property names the schema does not declare show
        as ``*``.
        """
        with self._lock:
            entry = self._entries.get((self.server, tool))
        if entry is not None:
            self._check_result(entry, result)

    def _check_result(self, entry: _Entry, result: Any) -> None:
        """:meth:`check_result` against the schema listed when the call was made."""
        if not self.check_output:
            return
        try:
            self._compare_output(entry, result)
        except Exception as exc:  # a record must never turn a call that ran into an error
            try:
                data = {"tool": entry.tool, "unchecked": _clean(type(exc).__name__, 60)}
                self._emit("mcp.output_mismatch", data)
            except Exception:  # noqa: S110  # nothing left to tell
                pass

    def _compare_output(self, entry: _Entry, result: Any) -> None:
        if get(result, "is_error") or get(result, "isError"):
            return
        structured = get(result, "structured_content")
        if structured is None:
            structured = get(result, "structuredContent")
        schema = entry.pin.definition.get("outputSchema")
        if structured is None or not schema:
            return
        try:
            problems = [p for p in check(schema, structured, hide_keys=True) if not p.extra]
        except SchemaError as exc:
            self._emit("mcp.output_mismatch", {"tool": entry.tool, "unchecked": _clean(exc, 120)})
            return
        if problems:
            shown = [_clean(p, 160) for p in problems[:5]]
            data = {"tool": entry.tool, "problems": shown, "count": len(problems)}
            self._emit("mcp.output_mismatch", data)

    async def _async_upstream(self, entry: _Entry, arguments: Mapping[str, Any]) -> str:
        self._bridge.home = asyncio.get_running_loop()
        return await self._upstream(entry, arguments, self._provenance())

    def _sync_upstream(self, entry: _Entry, arguments: Mapping[str, Any]) -> str:
        # runs after the gate decided, on the caller's thread; only the upstream call moves
        return str(self._bridge.run(self._upstream(entry, arguments, self._provenance())))

    # -- axioms ---------------------------------------------------------------------------

    def axioms(
        self,
        *,
        drift_level: Level = Level.LIMIT,
        unpinned_level: Level = Level.LIMIT,
        schema_level: Level | None = None,
        extra_level: Level | None = Level.ALERT,
    ) -> list[AxiomSpec]:
        """The rules for this server's tools. Add them to the gate.

        ``mcp-schema:<server>`` checks the arguments of each call against the input
        schema the server declared for the tool (see
        :func:`~aeon.axioms.builtin.schema_check`): ``schema_level`` when they break it,
        ``extra_level`` for a property it does not declare. It is off by default; pass
        ``schema_level=Level.LIMIT`` to add it. It protects the server from malformed
        calls; a call that fits the schema can still be a bad idea.

        ``mcp-pin:<server>`` objects to a call to a tool of this server whose last listing
        differs from its pin (``drift_level``) or that has no pin (``unpinned_level``). It
        looks the tool up when the call is decided, so an approval takes effect without a
        new listing. With ``pin_policy="record"`` the level is always ALERT.

        Annotations on the server's tools are only recorded in the pin; they never loosen
        a decision.
        """
        if Level.GO in (drift_level, unpinned_level):
            raise ValueError("levels must be ALERT, LIMIT or BLOCK")
        record = self.pin_policy == "record"

        def check(action: Action) -> Violation | None:
            if action.boundary != "mcp" or action.context.get("mcp_server", self.server) != (
                self.server
            ):
                return None  # a local tool, or another server's tool with the same name
            with self._lock:
                entry = self._by_name.get(action.tool)
                stale = entry is None and action.tool in self._handed
            if stale:
                level = Level.ALERT if record else drift_level
                return Violation(
                    f"mcp tool {_clean(action.tool, 80)} is no longer in the server's listing",
                    level,
                )
            if entry is None:
                return None
            status = self._status(entry)
            if status == "ok":
                return None
            level = Level.ALERT if record else drift_level if status == "drift" else unpinned_level
            what = (
                "changed since it was pinned"
                if status == "drift"
                else "has no pin in the lock file"
            )
            return Violation(f"mcp tool {_clean(action.tool, 80)} {what}", level)

        spec = AxiomSpec(
            name=f"mcp-pin:{self.server}",
            fn=check,
            level=drift_level,
            description="a tool of an MCP server differs from its pin or has none",
        )
        if schema_level is None:
            return [spec]
        return [spec, self._schema_axiom(schema_level, extra_level)]

    def _schema_axiom(self, level: Level, extra_level: Level | None) -> AxiomSpec:
        def lookup(tool: str) -> Any:
            with self._lock:
                entry = self._by_name.get(tool)
            if entry is None:
                return None
            return entry.pin.definition.get("inputSchema") or None

        inner = schema_check(lookup, level=level, extra_level=extra_level)

        def check(action: Action) -> Violation | None:
            if action.boundary != "mcp" or action.context.get("mcp_server", self.server) != (
                self.server
            ):
                return None
            found = inner.check(action)
            return None if found is None else Violation(found.reason, found.level)

        return AxiomSpec(
            name=f"mcp-schema:{self.server}",
            fn=check,
            level=level,
            description="arguments of an MCP tool call do not fit the tool's input schema",
        )

    # -- lifecycle ------------------------------------------------------------------------

    def close(self) -> None:
        """Stop the bridge thread. The session stays open: its owner closes it."""
        self._closed = True
        self._bridge.stop()

    async def aclose(self) -> None:
        """Async :meth:`close`."""
        await asyncio.to_thread(self.close)

    def __enter__(self) -> GatedMcp:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    async def __aenter__(self) -> GatedMcp:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()


def _event_digests(change: PinChange) -> dict[str, Any]:
    data: dict[str, Any] = {
        "desc_sha256": change.new.desc_sha256,
        "schema_sha256": change.new.schema_sha256,
    }
    if change.old is not None:
        data["pinned_desc_sha256"] = change.old.desc_sha256
        data["pinned_schema_sha256"] = change.old.schema_sha256
    if change.changed:
        data["changed"] = ", ".join(change.changed)
    return data
