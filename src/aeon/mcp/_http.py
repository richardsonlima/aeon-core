"""The HTTP front of the MCP proxy: clients reach it over streamable HTTP. Stdlib only.

One endpoint, ``/mcp``, on the loopback interface. A client sends one JSON-RPC message per
``POST`` and gets one JSON answer; there is no session and no event stream, so ``GET`` and
``DELETE`` answer 405 and the client is not told when the tool list changes. Every request
needs the bearer token, and its ``Host`` and ``Origin`` must be this address.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import hmac
import json
import signal
import socket
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from aeon.runtime.mcp import MAX_LINE, SUPPORTED_VERSIONS, log

__all__ = ["HttpFront", "Listen", "ListenError"]

ENDPOINT = "/mcp"
MIN_TOKEN = 16
"""Shortest bearer token accepted, in characters."""
MAX_CONNECTIONS = 32
"""Requests served at the same time; one more gets a 503."""
READ_TIMEOUT = 10.0
"""Longest wait for the next bytes of a request, in seconds."""
REQUEST_DEADLINE = 15.0
"""Longest time to receive a whole request, in seconds."""
DRAIN = 10.0
"""Longest wait for the calls in flight when the proxy stops, in seconds."""

_BUSY = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"

_LOOPBACK = ("127.0.0.1", "localhost", "::1")

Handle = Callable[[Any], "dict[str, Any] | None"]


class ListenError(OSError):
    """The proxy could not listen on the address it was given."""


@dataclass(frozen=True)
class Listen:
    """Where the proxy listens for clients, and the token they must send.

    Attributes:
        port: The TCP port; 0 lets the system choose one.
        token: The bearer token, at least 16 visible ASCII characters.
        host: ``127.0.0.1``, ``localhost`` (the same as ``127.0.0.1``) or ``::1``. There
            is no TLS, so no other address is accepted.

    Raises:
        ValueError: A host that is not loopback, a port out of range or a weak token.
    """

    port: int
    token: str = field(repr=False)
    host: str = "127.0.0.1"

    def __post_init__(self) -> None:
        if self.host not in _LOOPBACK:
            raise ValueError("the proxy listens on 127.0.0.1, localhost or ::1 only (no TLS)")
        if not 0 <= self.port <= 65535:
            raise ValueError("the port must be between 0 and 65535")
        if len(self.token) < MIN_TOKEN or not all("!" <= c <= "~" for c in self.token):
            raise ValueError(
                f"the listen token must be at least {MIN_TOKEN} visible ASCII characters"
            )


class _Handler(BaseHTTPRequestHandler):
    # One request per connection: no idle keep-alive threads, and bytes after a refused
    # request are never read as another request.
    protocol_version = "HTTP/1.1"
    server_version = "aeon-mcp-proxy"
    sys_version = ""
    timeout = READ_TIMEOUT
    server: HttpFront

    def setup(self) -> None:
        """Start the deadline: a client that sends slowly must not hold a slot."""
        super().setup()
        self._deadline = threading.Timer(REQUEST_DEADLINE, self._too_slow)
        self._deadline.daemon = True
        self._deadline.start()

    def _too_slow(self) -> None:
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def finish(self) -> None:
        """Stop the deadline, then flush and close."""
        self._deadline.cancel()
        super().finish()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - inherited name
        """Nothing is logged: a request line may hold a secret typed in the URL."""

    def _answer(
        self, status: int, doc: Any = None, headers: tuple[tuple[str, str], ...] = ()
    ) -> None:
        body = b"" if doc is None else json.dumps(doc, default=str).encode()
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        if doc is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _refuse(self, status: int, why: str, *headers: tuple[str, str]) -> None:
        # not a JSON-RPC error: a client that probes for a newer protocol falls back
        self._answer(status, {"error": why}, headers)
        self._linger()

    def _linger(self) -> None:
        """Take in what the client is still sending, so closing does not reset the answer.

        Bounded by the read timeout, the request deadline and twice the largest message.
        """
        left = 2 * MAX_LINE
        with contextlib.suppress(OSError, ValueError):
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            while left > 0 and (chunk := self.connection.recv(65536)):
                left -= len(chunk)

    def _one(self, name: str) -> str | None:
        """The header's only value; ``None`` when it is absent or sent more than once."""
        values = self.headers.get_all(name) or []
        return values[0].strip() if len(values) == 1 else None

    def _admitted(self) -> bool:
        """Check address, origin, token and path; answer and return ``False`` if refused."""
        if (self._one("Host") or "").lower() not in self.server.names:
            self._refuse(403, "unknown host")
        elif self.headers.get_all("Origin") and self._one("Origin") not in self.server.origins:
            self._refuse(403, "origin not allowed")
        elif not self.server.token_ok(self._one("Authorization")):
            self._refuse(401, "missing or wrong token", ("WWW-Authenticate", "Bearer"))
        elif urllib.parse.urlsplit(self.path).path != ENDPOINT:
            self._refuse(404, "not found")
        else:
            return True
        return False

    def _body(self) -> bytes | None:
        """The request body; answer and return ``None`` when it cannot be accepted."""
        length = self._one("Content-Length") or ""
        if self.headers.get_all("Transfer-Encoding") or not (length.isascii() and length.isdigit()):
            self._refuse(411, "send a Content-Length")
        elif len(length) > 12 or int(length) > MAX_LINE:
            self._refuse(413, f"message larger than {MAX_LINE} bytes")
        else:
            body = self.rfile.read(int(length))
            if len(body) == int(length):
                return body
            self._refuse(400, "incomplete body")
        return None

    def do_POST(self) -> None:
        """One JSON-RPC message in, one JSON answer (or 202 for a notification) out."""
        if not self._admitted():
            return
        media = (self._one("Content-Type") or "").partition(";")[0].strip().lower()
        if media != "application/json":
            return self._refuse(415, "send application/json")
        if self.headers.get_all("MCP-Protocol-Version") and (
            self._one("MCP-Protocol-Version") not in SUPPORTED_VERSIONS
        ):
            return self._refuse(
                400, f"unsupported protocol version; supported: {', '.join(SUPPORTED_VERSIONS)}"
            )
        body = self._body()
        if body is None:
            return None
        try:
            message = json.loads(body)
        except (ValueError, RecursionError):
            return self._refuse(400, "the body is not JSON")
        if not self.server.begin():
            return self._refuse(503, "the proxy is stopping")
        self._deadline.cancel()  # received: the upstream's own timeout applies from here
        try:
            self._reply(self.server.handle_message(message))
        finally:
            self.server.end()

    def _reply(self, response: dict[str, Any] | None) -> None:
        if response is None:
            return self._answer(202)
        return self._answer(400 if response.get("id") is None else 200, response)

    def _not_allowed(self) -> None:
        if self._admitted():
            self._refuse(405, "use POST", ("Allow", "POST"))

    do_GET = do_DELETE = do_PUT = do_PATCH = do_OPTIONS = _not_allowed  # noqa: N815


class HttpFront(ThreadingHTTPServer):
    """The listening socket. It is bound when created and answers once :meth:`run` is called."""

    daemon_threads = True
    block_on_close = False
    # On Windows this option would let a second process take a port already in use.
    allow_reuse_address = hasattr(socket, "AF_UNIX")

    def __init__(self, listen: Listen) -> None:
        self.address_family = socket.AF_INET6 if listen.host == "::1" else socket.AF_INET
        self._token = hashlib.sha256(listen.token.encode()).digest()
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._calls = threading.Condition()
        self._running = 0
        self._stopping = False
        self.handle_message: Handle = lambda _message: None
        # "localhost" binds 127.0.0.1 and the URL says so: a client given the name could try
        # ::1 first and hand the token to whoever listens there.
        host = "::1" if listen.host == "::1" else "127.0.0.1"
        try:
            super().__init__((host, listen.port), _Handler)
        except OSError as exc:
            why = exc.strerror or type(exc).__name__
            raise ListenError(f"cannot listen on {host} port {listen.port}: {why}") from None
        port = self.server_address[1]
        shown = "[::1]" if host == "::1" else host
        self.url = f"http://{shown}:{port}{ENDPOINT}"
        self.names = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", "[::1]")}
        if port == 80:  # clients leave the default port out
            self.names |= {"127.0.0.1", "localhost", "[::1]"}
        self.origins = {f"http://{name}" for name in self.names}

    def token_ok(self, header: str | None) -> bool:
        """Whether an ``Authorization`` header holds the token, compared in constant time."""
        scheme, _, sent = (header or "").partition(" ")
        digest = hashlib.sha256(sent.strip().encode("utf-8", "surrogateescape")).digest()
        return hmac.compare_digest(digest, self._token) and scheme.lower() == "bearer"

    def process_request(self, request: Any, client_address: Any) -> None:
        """Serve the request in a thread, or close it when too many are being served."""
        if not self._slots.acquire(blocking=False):
            with contextlib.suppress(OSError):
                request.settimeout(0.1)
                request.sendall(_BUSY)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        """Serve one request and free its slot."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that went away is not an error worth a traceback on stderr."""

    def begin(self) -> bool:
        """Count a call as in flight; ``False`` once the proxy is stopping."""
        with self._calls:
            if self._stopping:
                return False
            self._running += 1
            return True

    def end(self) -> None:
        """A call was answered."""
        with self._calls:
            self._running -= 1
            self._calls.notify_all()

    def _drain(self) -> None:
        """Stop accepting and wait for the calls in flight, so their results are recorded."""
        with self._calls:
            self._stopping = True
        self.server_close()
        with self._calls:
            if not self._calls.wait_for(lambda: self._running == 0, DRAIN):
                log(f"stopped with {self._running} calls still running")

    def run(self, handle: Handle, ready: Callable[[], None] | None = None) -> int:
        """Answer requests with ``handle`` until interrupted, terminated or :meth:`shutdown`.

        Each request runs in a copy of the caller's context, so a delegated scope opened
        around the proxy also holds in the request threads. ``ready`` is called once a
        signal would stop the proxy cleanly. Calls in flight get up to 10 seconds to finish;
        a second signal stops the wait.
        """
        context = contextvars.copy_context()
        self.handle_message = lambda message: context.copy().run(handle, message)

        def stop(_signum: int, _frame: Any) -> None:
            raise KeyboardInterrupt  # the caller then closes the upstream and the audit log

        main = threading.current_thread() is threading.main_thread()
        previous = signal.signal(signal.SIGTERM, stop) if main else None
        try:
            with contextlib.suppress(KeyboardInterrupt):
                if ready is not None:
                    ready()
                self.serve_forever(poll_interval=0.2)
            with contextlib.suppress(KeyboardInterrupt):
                self._drain()
        finally:
            if main:
                signal.signal(signal.SIGTERM, previous or signal.SIG_DFL)
        return 0
