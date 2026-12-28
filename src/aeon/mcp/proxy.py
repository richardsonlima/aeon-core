"""An MCP proxy: the gate in front of one upstream MCP server.

The MCP client (an IDE, a desktop assistant, an agent) starts ``aeon mcp proxy`` instead
of the server. The proxy starts the server as a subprocess, lists its tools through
:class:`~aeon.mcp.GatedMcp` (pins, events, the pin rule) and serves them over stdio
under their own names. Every ``tools/call`` is decided by the gate before it reaches the
server; a ``BLOCK``, or a ``LIMIT`` nobody approved, in enforce mode comes back as an
``isError`` result and the server is never called.

The upstream side needs the ``mcp`` package (``pip install 'aeon-core[mcp]'``); it is
imported only when a connection is opened. The front is the standard library JSON-RPC
server of :mod:`aeon.runtime.mcp`, over stdio or, with :class:`Listen`, over HTTP on the
loopback interface.

The proxy only sees the tools of the server behind it. It does not stop the client, or
anything else on the machine, from starting the server directly (see known limits).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import json
import os
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import IO, Any

from aeon._version import __version__
from aeon.adapters._common import blocked_message, get
from aeon.axioms import ActionBlocked, ActionLimited, Level, enforce
from aeon.axioms._types import name_set
from aeon.mcp._client import GatedMcp, _Entry, _render
from aeon.mcp._http import HttpFront, Listen
from aeon.runtime.mcp import INVALID_PARAMS, JsonRpcServer, RpcError, log

__all__ = ["SAFE_ENV", "Listen", "McpProxy", "Upstream", "UpstreamConnection", "upstream_env"]

SAFE_ENV = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
)
"""Environment variables the upstream server gets without being named with ``--env``."""

MAX_WIRE_RESULT = 4 * 1024 * 1024
"""Largest upstream result passed through as is, in JSON characters; a larger one is cut
to text."""

REFRESH_INTERVAL = 1.0
"""Least time between two listings caused by the server's list-changed notices, seconds."""


def upstream_env(
    keep: Iterable[str] = (), environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The environment for the upstream process: :data:`SAFE_ENV` plus the names in ``keep``.

    Nothing else from the proxy's environment reaches the server, so credentials the
    server needs are named one by one.
    """
    env = os.environ if environ is None else environ
    names = {*SAFE_ENV, *name_set(keep)}
    return {k: v for k, v in env.items() if k in names}


@dataclass(frozen=True)
class Upstream:
    """How to reach the upstream server: a program to start, or a URL.

    A program is started with its arguments, never through a shell. A URL is reached
    over the MCP streamable HTTP transport; it must be ``https``, or ``http`` on the
    loopback interface (exactly ``localhost``, ``127.0.0.1`` or ``::1``), so headers are
    not sent in clear over a network.

    Attributes:
        command: The program. It is not expanded (no ``~``, no ``$VAR``).
        args: Its arguments, passed as they are.
        env: The whole environment of the process (see :func:`upstream_env`).
        cwd: The working directory, or the proxy's own.
        url: The server's MCP endpoint, instead of ``command``.
        headers: HTTP headers sent with every request to ``url`` (an ``Authorization``
            header, for example).

    Raises:
        ValueError: Neither or both of ``command`` and ``url``, or a URL that is not
            ``https`` and not on the loopback interface.
    """

    command: str = ""
    args: tuple[str, ...] = ()
    env: Mapping[str, str] | None = None
    cwd: str | None = None
    url: str | None = None
    headers: Mapping[str, str] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if bool(self.command) == bool(self.url):
            raise ValueError("give the upstream either a command or a url")
        if self.url is not None:
            _check_url(self.url)

    def origin(self) -> str:
        """``scheme://host[:port]`` of the URL, without credentials, path or query."""
        if self.url is None:
            return ""
        parts = urllib.parse.urlsplit(self.url)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")


_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def _check_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ValueError("the upstream url must be http(s)://host/...")
    if parts.username or parts.password:
        raise ValueError("put credentials in a header, not in the url")
    try:
        parts.port  # noqa: B018 - raises on a port out of range
    except ValueError:
        raise ValueError("the upstream url has an invalid port") from None
    if parts.scheme == "http" and parts.hostname not in _LOOPBACK:
        raise ValueError("an http upstream must be on the loopback interface; use https")


class UpstreamConnection:
    """An MCP client session to the upstream server, on an event loop in its own thread.

    ``open()`` starts the thread, opens the session and returns it. Coroutines for the
    session are run with :meth:`run`. ``client`` builds the async context manager that
    yields the session; the default starts ``upstream`` with the ``mcp`` package.
    """

    def __init__(
        self,
        upstream: Upstream | None = None,
        *,
        client: Callable[[], Any] | None = None,
        on_message: Callable[[Any], None] | None = None,
        timeout: float = 30.0,
    ) -> None:
        if client is None and upstream is None:
            raise ValueError("give an upstream or a client")
        self.upstream = upstream
        self._client = client
        self._on_message = on_message
        self.timeout = timeout
        self.grace = 5.0  # past the client's own read timeout, before giving up on a call
        self.loop: asyncio.AbstractEventLoop | None = None
        self.session: Any = None
        self._thread: threading.Thread | None = None
        self._stop: asyncio.Event | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None

    def _make_client(self) -> Any:
        if self._client is not None:
            return self._client()
        try:
            from mcp import Client, StdioServerParameters
        except ImportError:  # pragma: no cover - depends on the environment
            raise RuntimeError(
                "the MCP proxy needs the mcp package: pip install 'aeon-core[mcp]'"
            ) from None
        up = self.upstream
        assert up is not None
        target: Any
        if up.url is not None:
            # looked up by name: the module does not re-export the factory for type checkers
            transport: Any = importlib.import_module("mcp.client.streamable_http")
            http = transport.create_mcp_http_client(headers=dict(up.headers or {}))
            target = transport.streamable_http_client(up.url, http_client=http)
        else:
            target = StdioServerParameters(
                command=up.command,
                args=list(up.args),
                env=dict(up.env) if up.env is not None else upstream_env(),
                cwd=up.cwd,
            )

        async def handler(message: Any) -> None:
            if self._on_message is not None:
                self._on_message(message)

        return Client(target, message_handler=handler, read_timeout_seconds=self.timeout)

    def describe(self) -> dict[str, Any]:
        """Who the upstream is: how it was reached, and what it says about itself.

        ``server_name``, ``server_version`` and ``protocol`` are declared by the server
        and not verified. No arguments, headers or URL paths are included.
        """
        up = self.upstream
        info: dict[str, Any] = {}
        if up is not None and up.url is not None:
            info.update(transport="http", origin=up.origin())
        elif up is not None:
            info.update(transport="stdio", command=os.path.basename(up.command), argc=len(up.args))
        server_info = getattr(self.session, "server_info", None)
        name, version = get(server_info, "name"), get(server_info, "version")
        protocol = getattr(self.session, "protocol_version", None)
        for key, value in (
            ("server_name", name),
            ("server_version", version),
            ("protocol", protocol),
        ):
            if isinstance(value, str) and value:
                info[key] = value[:128]
        return info

    def open(self) -> Any:
        """Start the thread and open the session; raise what opening it raised."""

        def main() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.loop = loop
            try:
                loop.run_until_complete(self._serve())
            finally:
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.close()

        self._thread = threading.Thread(target=main, name="aeon-mcp-upstream", daemon=True)
        self._thread.start()
        if not self._ready.wait(self.timeout):
            raise TimeoutError("the upstream MCP server did not start in time")
        if self._error is not None:
            raise self._error
        return self.session

    async def _serve(self) -> None:
        self._stop = asyncio.Event()
        try:
            async with self._make_client() as session:
                self.session = session
                self._ready.set()
                await self._stop.wait()
        except BaseException as exc:
            self._error = exc
            if not self._ready.is_set():
                self._ready.set()
                return
            log(f"upstream session ended: {type(exc).__name__}: {exc}")
        finally:
            self.session = None

    def run(self, coro: Any) -> Any:
        """Run ``coro`` on the session's loop and wait for its result."""
        loop = self.loop
        if loop is None or loop.is_closed() or self.session is None:
            coro.close()
            raise RuntimeError("the upstream MCP session is closed")
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()
            raise
        try:
            return future.result(self.timeout + self.grace)
        except concurrent.futures.TimeoutError:  # not the builtin one before Python 3.11
            future.cancel()  # a call the caller gave up on does not go on running
            raise TimeoutError("the upstream MCP server did not answer in time") from None
        except BaseException:
            future.cancel()
            raise

    @property
    def alive(self) -> bool:
        """The session is open."""
        return self.session is not None

    def close(self) -> None:
        """Close the session (which stops the server) and the thread."""
        loop, stop = self.loop, self._stop
        if loop is not None and stop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(stop.set)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=10)


def _to_wire(result: Any) -> dict[str, Any]:
    """An upstream ``CallToolResult`` as JSON for the client, cut to text when too large."""
    wire: Any
    if hasattr(result, "model_dump"):
        wire = result.model_dump(by_alias=True, exclude_none=True, mode="json")
    elif isinstance(result, Mapping):
        wire = dict(result)
    else:
        wire = None
    if isinstance(wire, dict):
        try:
            if len(json.dumps(wire, default=str)) <= MAX_WIRE_RESULT:
                return wire
        except (TypeError, ValueError, RecursionError):
            pass
    out: dict[str, Any] = {"content": [{"type": "text", "text": _render(result)}]}
    if get(result, "is_error") or get(result, "isError"):
        out["isError"] = True
    return out


def _refused(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


class McpProxy(JsonRpcServer):
    """The MCP front of the proxy: lists the gated tools and decides every call.

    Args:
        mcp: The :class:`GatedMcp` over the upstream session. Its gate decides every call.
        connection: Runs coroutines on the session's loop.
        name: The ``serverInfo`` name shown to the client.
        push: The client can be told that the tool list changed (not so over HTTP).
    """

    def __init__(
        self,
        mcp: GatedMcp,
        connection: UpstreamConnection,
        *,
        name: str = "aeon-mcp-proxy",
        push: bool = True,
    ) -> None:
        super().__init__()
        self.mcp = mcp
        self.connection = connection
        self.name = name
        self.version = __version__
        self.push = push
        self._out: IO[str] | None = None
        self._out_lock = threading.Lock()
        self._last_refresh = 0.0
        self._refresh_pending = False
        self._decide = enforce(
            self._call_upstream, gate=mcp.gate, agent=mcp.agent, to_action=mcp._to_action
        )

    def capabilities(self) -> dict[str, Any]:
        """Tools only; ``listChanged`` when the client can be told of a change."""
        return {"tools": {"listChanged": self.push}}

    # -- tools --------------------------------------------------------------------------

    def _visible(self) -> dict[str, _Entry]:
        names = {fn.__name__ for fn in self.mcp.tools()}
        with self.mcp._lock:
            return {n: e for n, e in self.mcp._by_name.items() if n in names}

    def _tools_list(self, _params: dict[str, Any]) -> dict[str, Any]:
        tools = []
        for name, entry in sorted(self._visible().items()):
            definition = entry.pin.definition
            tool: dict[str, Any] = {"name": name, "inputSchema": definition.get("inputSchema")}
            for key in ("title", "description", "annotations", "outputSchema"):
                if definition.get(key) is not None:
                    tool[key] = definition[key]
            tools.append(tool)
        return {"tools": tools}

    def _tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise RpcError(INVALID_PARAMS, "arguments must be an object")
        entry = self._visible().get(name) if isinstance(name, str) else None
        if entry is None:
            raise RpcError(INVALID_PARAMS, f"unknown tool: {str(name)[:80]!r}")
        try:
            result = self._decide(entry, arguments)
        except ActionLimited as exc:  # the proxy has no one to ask, so a LIMIT refuses
            return _refused(blocked_message(exc) + " (needs approval; the proxy cannot ask)")
        except ActionBlocked as exc:
            return _refused(blocked_message(exc))
        except Exception as exc:  # the upstream failed: report it, keep serving
            if not self.connection.alive:
                log("the upstream MCP server is gone")
                return _refused("the upstream MCP server is gone; restart the proxy")
            log(f"tool {entry.qualified} failed: {type(exc).__name__}")
            return _refused(f"upstream tool failed: {type(exc).__name__}")
        return _to_wire(result)

    def _call_upstream(self, entry: _Entry, arguments: Mapping[str, Any]) -> Any:
        # runs only after the gate decided; the upstream name is the one the server listed
        with self.mcp._lock:
            listed = (entry.server, entry.tool) in self.mcp._entries
        if not listed:
            return _refused(f"tool {entry.qualified} is no longer offered by the server")
        session = self.connection.session
        result = self.connection.run(session.call_tool(entry.tool, dict(arguments)))
        self.mcp._check_result(entry, result)
        return result

    # -- list changes -------------------------------------------------------------------

    def refresh(self) -> None:
        """List the upstream tools again, save new pins and tell the client."""
        self._last_refresh = time.monotonic()
        self.connection.run(self.mcp.refresh())
        self.save_pins()
        self.notify("notifications/tools/list_changed")

    def save_pins(self) -> None:
        """Write the lock file now, so pins recorded under ``record`` survive a kill."""
        pins = self.mcp.pins
        if pins.path is None or self.mcp.pin_policy != "record":
            return
        try:
            pins.save()
        except (OSError, ValueError) as exc:
            log(f"could not save the lock file: {type(exc).__name__}: {exc}")

    def on_upstream_message(self, message: Any) -> None:
        """Called on the session's loop for every message the server sends unasked."""
        root = getattr(message, "root", message)
        method = getattr(root, "method", None)
        if method is None and isinstance(root, Mapping):
            method = root.get("method")
        if method != "notifications/tools/list_changed" or self._refresh_pending:
            return
        self._refresh_pending = True
        wait = max(0.0, REFRESH_INTERVAL - (time.monotonic() - self._last_refresh))

        def later() -> None:
            time.sleep(wait)
            self._refresh_pending = False
            try:
                self.refresh()
            except Exception as exc:
                log(f"refresh after a list change failed: {type(exc).__name__}")

        threading.Thread(target=later, name="aeon-mcp-refresh", daemon=True).start()

    def notify(self, method: str) -> None:
        """Send a notification to the client, between two responses, never inside one."""
        out = self._out
        if out is None:
            return
        line = json.dumps({"jsonrpc": "2.0", "method": method}) + "\n"
        with self._out_lock:
            out.write(line)
            out.flush()

    # -- transport ----------------------------------------------------------------------

    def serve_streams(self, stdin: IO[str], stdout: IO[str]) -> int:
        """Serve the client on ``stdin``/``stdout``; responses and notices never interleave."""
        proxy = self

        class Locked:
            def write(self, text: str) -> int:
                with proxy._out_lock:
                    n = stdout.write(text)
                    stdout.flush()
                    return n

            def flush(self) -> None:
                return None

        self._out = stdout
        try:
            return super().serve_streams(stdin, Locked())  # type: ignore[arg-type]
        finally:
            self._out = None


def serve_proxy(
    upstream: Upstream,
    *,
    server: str,
    gate: Any,
    pins: Any,
    pin_policy: str = "record",
    allow: Iterable[str] | None = None,
    deny: Iterable[str] = (),
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
    client: Callable[[], Any] | None = None,
    on_ready: Callable[[dict[str, Any]], None] | None = None,
    timeout: float = 30.0,
    schema_level: Level | None = None,
    check_output: bool = False,
    listen: Listen | None = None,
) -> int:
    """Start the upstream server, list its tools and serve them until the client leaves.

    The pins recorded under ``record`` are saved to the lock file when the proxy exits.
    ``on_ready`` gets ``{"server", "tools", "mode"}`` once the tools are listed; without
    it a line is logged to stderr. ``timeout`` bounds the start and each upstream call,
    in seconds. ``schema_level`` adds the argument check of
    :meth:`~aeon.mcp.GatedMcp.axioms` at that level; ``None`` (the default) leaves it out.
    ``check_output`` records results that do not fit the tool's output schema.

    With ``listen`` the clients reach the proxy over HTTP on that address instead of
    ``stdin``/``stdout``, and it serves until it is interrupted; ``on_ready`` then also
    gets the ``url``. Every client shares the proxy's gate and its one agent name.
    """
    front = HttpFront(listen) if listen is not None else None  # a taken port fails here
    try:
        return _serve(
            upstream,
            front,
            server=server,
            gate=gate,
            pins=pins,
            pin_policy=pin_policy,
            allow=allow,
            deny=deny,
            stdin=stdin,
            stdout=stdout,
            client=client,
            on_ready=on_ready,
            timeout=timeout,
            schema_level=schema_level,
            check_output=check_output,
        )
    finally:
        if front is not None:
            front.server_close()


def _serve(
    upstream: Upstream,
    front: HttpFront | None,
    *,
    server: str,
    gate: Any,
    pins: Any,
    pin_policy: str,
    allow: Iterable[str] | None,
    deny: Iterable[str],
    stdin: IO[str] | None,
    stdout: IO[str] | None,
    client: Callable[[], Any] | None,
    on_ready: Callable[[dict[str, Any]], None] | None,
    timeout: float,
    schema_level: Level | None,
    check_output: bool,
) -> int:
    holder: list[McpProxy] = []

    def on_message(message: Any) -> None:
        if holder:
            holder[0].on_upstream_message(message)

    conn = UpstreamConnection(upstream, client=client, on_message=on_message, timeout=timeout)
    session = conn.open()
    mcp = GatedMcp(
        session,
        server=server,
        gate=gate,
        pins=pins,
        pin_policy=pin_policy,  # type: ignore[arg-type]
        allow=allow,
        deny=deny,
        prefix=False,
        check_output=check_output,
    )
    for spec in mcp.axioms(schema_level=schema_level):
        mcp._gate().axioms.add(spec)
    mcp._emit("mcp.upstream", conn.describe())  # declared identity, not verified
    proxy = McpProxy(mcp, conn, name=f"aeon-proxy:{server}", push=front is None)
    try:
        conn.run(mcp.refresh())
        proxy.save_pins()
        holder.append(proxy)  # list-change notices count from here on
        ready = {"server": server, "tools": len(proxy._visible()), "mode": mcp._gate().mode.value}
        if front is not None:
            ready["url"] = front.url

        def announce() -> None:
            if on_ready is not None:
                on_ready(ready)
                return
            where = f", listening on {front.url}" if front is not None else ""
            log(f"ready: {ready['tools']} tools of {server!r}, mode {ready['mode']}{where}")

        if front is not None:
            return front.run(proxy.handle, announce)
        announce()
        return proxy.serve_streams(stdin or sys.stdin, stdout or sys.stdout)
    finally:
        proxy.save_pins()
        mcp.close()
        conn.close()
