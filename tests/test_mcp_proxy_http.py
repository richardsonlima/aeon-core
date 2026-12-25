"""Tests for the HTTP front of ``aeon mcp proxy`` (``--listen``)."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aeon.audit import AuditLog, MemoryBackend
from aeon.axioms import Gate, Scope, delegated
from aeon.axioms.builtin import deny_tools
from aeon.cli.main import main
from aeon.mcp import PinStore, _http
from aeon.mcp._http import HttpFront
from aeon.mcp.proxy import Listen, Upstream, serve_proxy
from aeon.runtime.mcp import MAX_LINE

TOKEN = "correct-horse-battery-staple"
FIXTURE = str(Path(__file__).parent / "fixtures" / "fake_mcp_server.py")
SCHEMA = {"type": "object", "properties": {"to": {"type": "string"}}}


class Session:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.active = self.most = 0
        self.hold = 0.0  # seconds each call takes

    async def list_tools(self, cursor: str | None = None) -> Any:
        tools = [
            {"name": n, "description": f"{n}.", "inputSchema": SCHEMA}
            for n in ("get_ticket", "send_email")
        ]
        return {"tools": tools}

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        self.active += 1
        self.most = max(self.most, self.active)
        await asyncio.sleep(self.hold)
        self.active -= 1
        return {"content": [{"type": "text", "text": f"{name} ok"}]}


@pytest.fixture
def proxy(monkeypatch: Any) -> Iterator[Any]:
    """A proxy over an in-process session, listening on a port the system chose."""
    session = Session()
    fronts: list[HttpFront] = []
    init = HttpFront.__init__

    def keep(self: HttpFront, listen: Listen) -> None:
        init(self, listen)
        fronts.append(self)

    monkeypatch.setattr(HttpFront, "__init__", keep)

    @asynccontextmanager
    async def client() -> Any:
        yield session

    audit = AuditLog(MemoryBackend())
    ready: list[dict[str, Any]] = []
    up = threading.Event()

    def on_ready(info: dict[str, Any]) -> None:
        ready.append(info)
        up.set()

    codes: list[int] = []

    def serve() -> None:
        codes.append(
            serve_proxy(
                Upstream("unused"),
                server="tickets",
                gate=Gate([deny_tools(["send_email"])], mode="enforce", audit=audit),
                pins=PinStore(),
                client=client,
                on_ready=on_ready,
                listen=Listen(0, TOKEN),
            )
        )

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert up.wait(10)
    port = int(ready[0]["url"].rsplit(":", 1)[1].split("/")[0])
    yield SimpleNamespace(port=port, ready=ready[0], session=session, audit=audit, front=fronts[0])
    fronts[0].shutdown()
    thread.join(10)
    assert codes == [0]
    audit.close()


def send(
    port: int,
    message: Any = None,
    *,
    method: str = "POST",
    path: str = "/mcp",
    raw: bytes | None = None,
    **headers: str | None,
) -> tuple[int, Any, http.client.HTTPMessage]:
    """One request; ``Name=None`` leaves a default header out."""
    sent: dict[str, str | None] = {
        "Host": f"127.0.0.1:{port}",
        "Authorization": f"Bearer {TOKEN}",
        "Content-Type": "application/json",
    }
    sent.update({k.replace("_", "-"): v for k, v in headers.items()})
    body = raw if raw is not None else json.dumps(message).encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    if "Content-Length" not in sent:
        sent["Content-Length"] = str(len(body))
    for name, value in sent.items():
        if value is not None:
            conn.putheader(name, value)
    conn.endheaders(body)
    response = conn.getresponse()
    data = response.read()
    conn.close()
    return response.status, json.loads(data) if data else None, response.headers


def rpc(method: str, i: int = 1, **params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": i, "method": method, "params": params}


CALL = rpc("tools/call", name="get_ticket", arguments={"to": "x"})


def test_a_client_lists_and_calls_and_a_blocked_call_never_reaches_the_server(proxy: Any) -> None:
    status, doc, headers = send(proxy.port, rpc("initialize", protocolVersion="2025-06-18"))
    assert status == 200 and headers["Content-Type"] == "application/json"
    assert doc["result"]["protocolVersion"] == "2025-06-18"
    assert doc["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert "Mcp-Session-Id" not in headers
    status, doc, _ = send(proxy.port, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert (status, doc) == (202, None)
    status, doc, _ = send(proxy.port, rpc("tools/list"), MCP_Protocol_Version="2025-06-18")
    assert [t["name"] for t in doc["result"]["tools"]] == ["get_ticket", "send_email"]
    assert send(proxy.port, CALL)[1]["result"]["content"][0]["text"] == "get_ticket ok"
    status, doc, _ = send(proxy.port, rpc("tools/call", name="send_email", arguments={"to": "a"}))
    assert status == 200 and doc["result"]["isError"] is True
    assert proxy.session.calls == [("get_ticket", {"to": "x"})]
    assert proxy.audit.flush(5)
    decided = [r["data"] for r in proxy.audit.records() if r["type"] == "decision"]
    assert [d["boundary"] for d in decided] == ["mcp", "mcp"]
    assert TOKEN not in json.dumps(list(proxy.audit.records()))


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Authorization": None}, 401),
        ({"Authorization": "Bearer wrong-token-wrong-token"}, 401),
        ({"Authorization": f"Basic {TOKEN}"}, 401),
        ({"Authorization": TOKEN}, 401),
        ({"Authorization": f"Bearer {TOKEN}é".encode().decode("latin-1")}, 401),
        ({"Host": "evil.example"}, 403),
        ({"Host": "127.0.0.1:1"}, 403),
        ({"Host": None}, 403),
        ({"Origin": "https://evil.example"}, 403),
        ({"Origin": "null"}, 403),
        ({"Content-Type": "text/plain"}, 415),
        ({"Content-Type": None}, 415),
        ({"Content-Length": None}, 411),
        ({"Content-Length": "-1"}, 411),
        ({"Content-Length": "9" * 11}, 413),
        ({"Content-Length": "9" * 5000}, 413),
        ({"Content-Length": str(MAX_LINE + 1)}, 413),
        ({"Transfer-Encoding": "chunked"}, 411),
        ({"MCP-Protocol-Version": "2026-07-28"}, 400),
    ],
)
def test_a_request_that_does_not_belong_is_refused_before_the_gate(
    proxy: Any, headers: dict[str, str | None], status: int
) -> None:
    got, doc, answer = send(proxy.port, CALL, **headers)
    assert got == status and "jsonrpc" not in doc
    assert answer["Connection"] == "close"
    assert ("WWW-Authenticate" in answer) == (status == 401)
    assert proxy.session.calls == []
    assert proxy.audit.flush(5)
    assert not [r for r in proxy.audit.records() if r["type"] == "decision"]


def test_a_repeated_header_is_refused(proxy: Any) -> None:
    body = json.dumps(CALL)
    for extra, status in (
        (f"Host: 127.0.0.1:{proxy.port}\r\n", b"403"),
        (f"Authorization: Bearer {TOKEN}\r\n", b"401"),
        (f"Content-Length: {len(body)}\r\n", b"411"),
    ):
        with socket.create_connection(("127.0.0.1", proxy.port), 10) as s:
            s.sendall(
                f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{proxy.port}\r\n"
                f"Authorization: Bearer {TOKEN}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n{extra}\r\n{body}".encode()
            )
            assert s.recv(4096).split()[1] == status
    assert proxy.session.calls == []


def test_the_own_origin_and_every_loopback_name_are_accepted(proxy: Any) -> None:
    for name in ("127.0.0.1", "localhost", "LOCALHOST", "[::1]"):
        assert send(proxy.port, CALL, Host=f"{name}:{proxy.port}")[0] == 200
    assert send(proxy.port, CALL, Origin=f"http://localhost:{proxy.port}")[0] == 200


def test_other_methods_paths_and_bodies(proxy: Any) -> None:
    for method in ("GET", "DELETE", "PUT", "PATCH", "OPTIONS"):
        status, _, headers = send(proxy.port, method=method, raw=b"")
        assert status == 405 and headers["Allow"] == "POST"
    assert send(proxy.port, method="GET", raw=b"", Authorization=None)[0] == 401
    assert send(proxy.port, CALL, path="/other")[0] == 404
    assert send(proxy.port, CALL, path="/mcp?x=1")[0] == 200
    assert send(proxy.port, raw=b"{not json")[0] == 400
    assert send(proxy.port, raw=b"[" * 100_000)[0] == 400
    assert send(proxy.port, raw=b"\xff\xfe")[0] == 400
    status, doc, _ = send(proxy.port, [CALL])  # batches are not part of this protocol
    assert status == 400 and doc["error"]["code"] == -32600
    status, doc, _ = send(proxy.port, rpc("nope"))
    assert status == 200 and doc["error"]["code"] == -32601


def test_requests_are_answered_at_the_same_time_up_to_a_limit(proxy: Any, monkeypatch: Any) -> None:
    results: list[int] = []
    proxy.session.hold = 0.5
    threads = [
        threading.Thread(target=lambda: results.append(send(proxy.port, CALL)[0]))
        for _ in range(12)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results == [200] * 12
    assert proxy.session.most > 1
    proxy.session.hold = 0.0
    full = _http.MAX_CONNECTIONS
    for _ in range(200):  # every handler thread has given its slot back
        if proxy.front._slots._value == full:
            break
        time.sleep(0.02)
    monkeypatch.setattr(proxy.front, "_slots", threading.BoundedSemaphore(1))
    with socket.create_connection(("127.0.0.1", proxy.port), 5) as held:
        held.sendall(b"POST /mcp HTTP/1.1\r\n")  # holds the only slot
        time.sleep(0.3)
        with socket.create_connection(("127.0.0.1", proxy.port), 5) as second:
            assert second.recv(100).startswith(b"HTTP/1.1 503 ")
    for _ in range(50):  # the slot comes back once the held connection is gone
        time.sleep(0.05)
        try:
            if send(proxy.port, CALL)[0] == 200:
                break
        except (http.client.HTTPException, OSError):
            continue
    else:
        pytest.fail("the slot was not freed")


def test_a_refusal_reaches_a_client_that_is_still_sending(proxy: Any) -> None:
    head = f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{proxy.port}\r\nContent-Length: 3000000\r\n"
    head += "Content-Type: application/json\r\nAuthorization: Bearer wrong-wrong-wrong\r\n\r\n"
    with socket.create_connection(("127.0.0.1", proxy.port), 5) as s:
        s.sendall(head.encode())
        time.sleep(0.1)  # the refusal is sent before the body arrives
        for _ in range(3):
            s.sendall(b"x" * 1_000_000)
        assert s.recv(100).startswith(b"HTTP/1.1 401 ")


def test_stopping_waits_for_the_calls_in_flight(proxy: Any) -> None:
    proxy.session.hold = 0.8
    got: list[tuple[int, Any]] = []
    caller = threading.Thread(target=lambda: got.append(send(proxy.port, CALL)[:2]))
    caller.start()
    for _ in range(200):
        if proxy.session.active:
            break
        time.sleep(0.01)
    proxy.front.shutdown()
    caller.join(10)
    assert got[0][0] == 200 and "isError" not in got[0][1]["result"]
    assert proxy.audit.flush(5)
    assert [r["type"] for r in proxy.audit.records()][-1] == "result"


def test_a_silent_client_is_dropped(proxy: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(_http._Handler, "timeout", 0.2)
    with socket.create_connection(("127.0.0.1", proxy.port), 5) as s:
        s.sendall(b"POST /mcp HTTP/1.1\r\n")
        assert s.recv(10) == b""


def test_a_client_that_trickles_bytes_is_dropped(proxy: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(_http, "REQUEST_DEADLINE", 0.5)
    with socket.create_connection(("127.0.0.1", proxy.port), 5) as s:
        s.settimeout(0.05)
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                s.sendall(b"P")  # always within the timeout of one read
                if s.recv(10) == b"":
                    break
            except TimeoutError:
                continue
            except OSError:  # the connection was reset
                break
        else:
            pytest.fail("the client kept its slot")


def test_a_scope_opened_around_the_proxy_holds_for_http_clients() -> None:
    session = Session()

    @asynccontextmanager
    async def client() -> Any:
        yield session

    ready: list[str] = []
    up = threading.Event()

    def on_ready(info: dict[str, Any]) -> None:
        ready.append(info["url"])
        up.set()

    front: list[HttpFront] = []

    def serve() -> None:
        with delegated(Scope(tools=["get_ticket"]), agent="default"):
            serve_proxy(
                Upstream("unused"),
                server="tickets",
                gate=Gate(mode="enforce"),
                pins=PinStore(),
                client=client,
                on_ready=on_ready,
                listen=Listen(0, TOKEN),
            )

    run = HttpFront.run

    def keep(self: HttpFront, handle: Any, ready: Any = None) -> int:
        front.append(self)
        return run(self, handle, ready)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(HttpFront, "run", keep)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        assert up.wait(10)
        port = int(ready[0].rsplit(":", 1)[1].split("/")[0])
        assert "isError" not in send(port, CALL)[1]["result"]
        denied = rpc("tools/call", name="send_email", arguments={"to": "a"})
        assert send(port, denied)[1]["result"]["isError"] is True
        front[0].shutdown()
        thread.join(10)
    assert session.calls == [("get_ticket", {"to": "x"})]


def test_localhost_is_served_and_shown_as_an_address() -> None:
    front = HttpFront(Listen(0, TOKEN, host="localhost"))
    try:
        assert front.url.startswith("http://127.0.0.1:")
        assert front.server_address[0] == "127.0.0.1"
    finally:
        front.server_close()


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"host": "0.0.0.0"}, "127.0.0.1"),
        ({"host": "192.168.0.2"}, "127.0.0.1"),
        ({"port": 70000}, "port"),
        ({"token": "short"}, "16"),
        ({"token": "a token with some spaces"}, "visible"),
    ],
)
def test_listen_takes_loopback_and_a_real_token_only(kw: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Listen(**{"port": 1, "token": TOKEN, **kw})
    assert TOKEN not in repr(Listen(1, TOKEN))


def test_the_token_variable_is_not_accepted_as_a_header(monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setenv("PROXY_TOKEN", TOKEN)
    argv = ["mcp", "proxy", "--server", "t", "--listen", "1", "--listen-token", "PROXY_TOKEN"]
    argv += ["--url", "https://mcp.example.com/mcp", "--header", "X-Key=PROXY_TOKEN"]
    assert main(argv) == 1
    assert "would hand" in capsys.readouterr().err


def test_the_command_names_a_taken_port(monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setenv("PROXY_TOKEN", TOKEN)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        argv = ["mcp", "proxy", "--server", "t", "--listen", str(port)]
        argv += ["--listen-token", "PROXY_TOKEN", "--url", "https://mcp.example.com/mcp"]
        assert main(argv) == 1
    assert f"cannot listen on 127.0.0.1 port {port}" in capsys.readouterr().err


def test_a_taken_port_fails_before_the_server_starts() -> None:
    started: list[bool] = []

    def client() -> Any:
        started.append(True)
        raise AssertionError("not reached")

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        with pytest.raises(OSError):
            serve_proxy(
                Upstream("unused"),
                server="t",
                gate=Gate(),
                pins=PinStore(),
                client=client,
                listen=Listen(s.getsockname()[1], TOKEN),
            )
    assert started == []


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--listen", "8790"], "needs --listen-token"),
        (["--listen-token", "PROXY_TOKEN"], "goes with --listen"),
        (["--listen", "nope", "--listen-token", "PROXY_TOKEN"], "expected PORT"),
        (["--listen", ":8790", "--listen-token", "PROXY_TOKEN"], "expected PORT"),
        (["--listen", "8790", "--listen-token", "UNSET_TOKEN"], "is not set"),
        (["--listen", "8790", "--listen-token", "deadbeef" * 8], "is not set"),
        (["--listen", "0.0.0.0:8790", "--listen-token", "PROXY_TOKEN"], "no TLS"),
        (["--listen", "1", "--listen-token", "PROXY_TOKEN", "--env", "PROXY_TOKEN"], "hand"),
        (["--listen", "8790", "--listen-token", "sk-live-1!"], "needs --listen-token"),
    ],
)
def test_listen_mistakes_are_reported_without_the_token(
    argv: list[str], message: str, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.setenv("PROXY_TOKEN", TOKEN)
    monkeypatch.delenv("UNSET_TOKEN", raising=False)
    assert main(["mcp", "proxy", "--server", "t", *argv, "--", "unused"]) == 1
    err = capsys.readouterr().err
    assert message in err and TOKEN not in err
    assert "sk-live" not in err and "deadbeef" not in err


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize("stop", ["SIGTERM", "SIGINT"])
def test_the_command_serves_a_real_client_and_stops_on_a_signal(stop: str, tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    if signal.getsignal(getattr(signal, stop)) is signal.SIG_IGN:
        pytest.skip(f"{stop} is ignored here (a background shell job), and children inherit it")
    import importlib

    from mcp import Client

    (tmp_path / "deny.py").write_text(
        "from aeon.axioms.builtin import deny_tools\nDENY = deny_tools(['send_email'])\n"
    )
    (tmp_path / "aeon.toml").write_text(
        '[aeon]\nmode = "enforce"\naxioms = ["deny.py"]\n[aeon.audit]\npath = "audit.jsonl"\n'
    )
    sent = tmp_path / "sent.txt"
    sent.write_text("")
    env = {
        **os.environ,
        "AEON_AUDIT": str(tmp_path / "audit.jsonl"),
        "PROXY_TOKEN": TOKEN,
        "FAKE_MCP_SENT": str(sent),
    }
    argv = [sys.executable, "-m", "aeon", "mcp", "proxy", "--json", "--server", "tickets"]
    argv += ["--listen", "0", "--listen-token", "PROXY_TOKEN", "--env", "FAKE_MCP_SENT"]
    argv += ["--", sys.executable, FIXTURE]
    proc = subprocess.Popen(argv, cwd=tmp_path, env=env, stderr=subprocess.PIPE, text=True)
    watchdog = threading.Timer(60, proc.kill)  # a proxy that hangs fails the test
    watchdog.start()
    try:
        assert proc.stderr is not None
        ready: dict[str, Any] = {}
        for line in proc.stderr:
            if line.startswith("{"):
                ready = json.loads(line)
                break
        assert ready["event"] == "ready" and ready["tools"] == 2

        async def session() -> tuple[list[str], Any, Any]:
            transport: Any = importlib.import_module("mcp.client.streamable_http")
            http = transport.create_mcp_http_client(headers={"Authorization": f"Bearer {TOKEN}"})
            async with Client(
                transport.streamable_http_client(ready["url"], http_client=http)
            ) as client:
                tools = [t.name for t in (await client.list_tools()).tools]
                good = await client.call_tool("get_ticket", {"id": "7"})
                return tools, good, await client.call_tool("send_email", {"to": "a@b.c"})

        tools, good, bad = asyncio.run(asyncio.wait_for(session(), 30))
        assert tools == ["get_ticket", "send_email"]
        assert "printer jam" in str(good.content) and bad.is_error is True
        assert sent.read_text() == ""
        proc.send_signal(getattr(signal, stop))
        assert proc.wait(15) == 0
    finally:
        watchdog.cancel()
        proc.kill()
        proc.wait()
        if proc.stderr is not None:
            proc.stderr.close()
    events = [json.loads(x)["type"] for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert "mcp.upstream" in events and events.count("decision") == 2
