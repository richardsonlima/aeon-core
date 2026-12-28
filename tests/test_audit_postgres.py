"""The Postgres audit backend.

The tests that need a server read its URL from ``AEON_TEST_POSTGRES`` and are skipped
without it; CI sets it, with ``AEON_REQUIRE_POSTGRES=1`` so that a skip there is a failure.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from aeon.audit import AuditLog, MemoryBackend, _postgres, anchor, open_backend, read, verify
from aeon.audit.backends import BackendError
from aeon.axioms import Action, Gate
from aeon.axioms.builtin import deny_tools
from aeon.cli.main import main
from aeon.config import Config, ConfigError, build_gate, load_config

SERVER = os.environ.get("AEON_TEST_POSTGRES", "")
if os.environ.get("AEON_REQUIRE_POSTGRES"):
    assert SERVER, "AEON_REQUIRE_POSTGRES is set but AEON_TEST_POSTGRES is not"
    import psycopg
else:
    psycopg = pytest.importorskip("psycopg") if SERVER else None

needs_server = pytest.mark.skipif(not SERVER, reason="AEON_TEST_POSTGRES is not set")
KEY = b"k" * 32


@pytest.fixture
def url() -> Iterator[str]:
    """A URL whose connections resolve to a schema of their own."""
    schema = f"t_{uuid.uuid4().hex}"
    with psycopg.connect(SERVER, autocommit=True) as con:
        con.execute(f"CREATE SCHEMA {schema}")
    yield f"{SERVER}{'&' if '?' in SERVER else '?'}options=-csearch_path%3D{schema}"
    with psycopg.connect(SERVER, autocommit=True) as con:
        con.execute(f"DROP SCHEMA {schema} CASCADE")


def sql(url: str, query: str, *params: Any) -> list[tuple[Any, ...]]:
    with psycopg.connect(url, autocommit=True) as con:
        cur = con.execute(query, params)
        return cur.fetchall() if cur.description else []


def wait_for(condition: Any, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


# -- without a server ----------------------------------------------------------------------


class DoubtfulBackend(MemoryBackend):
    """Fails one append, before or after storing it, and can say which."""

    def __init__(self, *, stored: bool, unreachable: int = 0) -> None:
        super().__init__()
        self.stored = stored
        self.unreachable = unreachable
        self.failed = threading.Event()
        self.reachable = threading.Event()
        self.reachable.set()

    def append(self, records: list[dict[str, Any]]) -> None:
        if self.failed.is_set():
            return super().append(records)
        if self.stored:
            super().append(records)
        self.failed.set()
        raise ConnectionError("connection lost")

    def holds(self, seq: int, record_hash: str) -> bool:
        if self.unreachable or not self.reachable.is_set():
            self.unreachable = max(0, self.unreachable - 1)
            raise ConnectionError("still down")
        return any(r["seq"] == seq and r["hash"] == record_hash for r in self.records)


@pytest.mark.parametrize("unreachable", [0, 2])
@pytest.mark.parametrize("stored", [True, False])
def test_a_batch_in_doubt_is_written_exactly_once(stored: bool, unreachable: int) -> None:
    be = DoubtfulBackend(stored=stored, unreachable=unreachable)
    log = AuditLog(be, key=KEY)
    for i in range(5):
        log.emit("e", {"i": i})
    assert log.flush(10)
    log.emit("e", {"i": 5})
    assert log.flush(10)
    log.close()
    assert [r["data"]["i"] for r in be.records if r["type"] == "e"] == list(range(6))
    assert [r["type"] for r in be.records].count("audit.open") == 1
    assert [r["type"] for r in be.records].count("audit.backend_error") == 1
    assert log.verify(keys=[KEY], require_mac=True).ok
    assert (log.stats.dropped, log.pending) == (0, 0)
    assert log.stats.written == len(be.records)


def test_a_key_rotation_in_a_batch_in_doubt_is_kept() -> None:
    be = DoubtfulBackend(stored=True)
    new = b"n" * 32
    log = AuditLog(be, key=KEY)
    log.rotate_key(new)
    log.emit("e", {})
    assert log.flush(10)
    log.close()
    assert [r["type"] for r in be.records].count("audit.key_rotated") == 1
    assert log.verify(keys=[KEY, new], require_mac=True).ok


def test_events_dropped_while_in_doubt_but_stored_are_not_reported_lost() -> None:
    be = DoubtfulBackend(stored=True)
    be.reachable.clear()
    log = AuditLog(be, maxsize=4)
    log.emit("e", {"i": 0})
    assert be.failed.wait(5)
    n = 1
    deadline = time.monotonic() + 10
    while log.stats.dropped == 0 and time.monotonic() < deadline:
        log.emit("e", {"i": n})
        n += 1
        time.sleep(0.02)
    be.reachable.set()
    assert log.flush(10)
    log.close()
    kept = [r["data"]["i"] for r in be.records if r["type"] == "e"]
    assert kept[0] == 0
    assert len(kept) == len(set(kept))
    assert len(kept) + log.stats.dropped == n
    assert log.verify().ok


def test_an_anchor_counts_a_confirmed_batch() -> None:
    be = DoubtfulBackend(stored=True)
    seen: list[dict[str, Any]] = []
    log = AuditLog(be, anchor=seen.append, anchor_every=2)
    log.emit("e", {})
    assert log.flush(10)
    log.close()
    assert log.verify(anchors=seen).ok
    # audit.open and e are the batch in doubt; the outage record comes after it
    assert [cp["seq"] for cp in seen] == [1, 2]


def test_the_config_keeps_a_url_as_it_is(tmp_path: Path) -> None:
    cfg = Config(audit="postgresql://db/aeon", root=tmp_path)
    assert cfg.audit_location() == "postgresql://db/aeon"


def test_without_the_driver_the_error_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(BackendError, match=r"aeon-core\[postgres\]"):
        open_backend("postgresql://db/aeon")
    with pytest.raises(ConfigError, match=r"aeon-core\[postgres\]"):
        build_gate(Config(audit="postgresql://db/aeon"))


@pytest.mark.parametrize(
    "bad",
    [
        "postgresql://me:hunter2@db/aeon",
        "postgres://db/aeon?password=hunter2",
        "postgresql://db/aeon?sslpassword=hunter2",
        "postgresql://me:hunter2@db:notaport/aeon",
        "postgresql://me:hunter2@db/aeon?nosuch=1",
        "postgresql://me:x/hunter2@db/aeon",
        "postgresql://me:123/hunter2@db/aeon",
        "postgresql://me:123?hunter2@db/aeon",
        "postgresql://me:hunter2",
    ],
)
def test_a_url_with_a_password_is_refused_and_not_repeated(
    bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("psycopg")
    with pytest.raises(BackendError) as err:
        open_backend(bad)
    assert "hunter2" not in str(err.value)
    assert main(["audit", "verify", "--file", bad]) == 1
    assert "hunter2" not in "".join(capsys.readouterr())


def test_an_unreachable_server_is_reported_without_a_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    pytest.importorskip("psycopg")
    with socket.socket() as s:  # bound, never listening
        s.bind(("127.0.0.1", 0))
        dead = f"postgresql://127.0.0.1:{s.getsockname()[1]}/aeon"
        assert main(["audit", "tail", "--file", dead]) == 1
    err = capsys.readouterr().err
    assert "cannot read the audit log" in err
    assert "unexpected" not in err


# -- with a server -------------------------------------------------------------------------


@needs_server
def test_chain_survives_a_reopen_and_verifies_with_macs_and_anchors(url: str) -> None:
    with AuditLog(url, key=KEY) as log:
        for i in range(600):  # more than two batches
            log.emit("e", {"i": i, "f": 1.0, "big": 10**30, "small": 1e-7})
    with AuditLog(url, key=KEY) as log:
        log.emit("e", {"i": 600})
    cp = anchor(url, key=KEY)
    r = verify(url, keys=[KEY], require_mac=True, anchors=[cp])
    assert r.ok, r.reason
    assert (r.records, r.macs_checked, r.anchors_checked) == (602, 602, 1)
    assert [x["data"]["i"] for x in read(url) if x["type"] == "e"] == list(range(601))


@needs_server
def test_values_a_database_could_refuse_do_not_stop_the_log(url: str) -> None:
    odd = [
        "nul\x00byte",
        "lone\ud800surrogate",
        "\U0001f600é",
        "x" * 10_000,
        "\u00e9" * 5_000,
        uuid.uuid4(),
        7,
        None,
        ["a"],
    ]
    with AuditLog(url) as log:
        for v in odd:
            log.emit("decision", {"agent": v, "tool": v, "chain_id": v})
        assert log.flush(10)
        assert log.stats.backend_errors == 0
    r = verify(url)
    assert r.ok, r.reason
    assert r.records == len(odd)


@needs_server
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("UPDATE aeon_audit SET body = replace(body, 'alice', 'mallory') WHERE seq = 3", "column"),
        ("UPDATE aeon_audit SET agent = 'mallory' WHERE seq = 3", "column agent"),
        ("UPDATE aeon_audit SET verdict = NULL WHERE seq = 3", "column verdict"),
        ("UPDATE aeon_audit SET hash = 'x' WHERE seq = 3", "column hash"),
        ("UPDATE aeon_audit SET body = '{' WHERE seq = 3", "invalid JSON"),
        ("UPDATE aeon_audit SET body = '[]' WHERE seq = 3", "not a JSON object"),
        ("UPDATE aeon_audit SET body = repeat('[', 100000) WHERE seq = 3", "invalid JSON"),
        ("DELETE FROM aeon_audit WHERE seq = 3", "sequence gap"),
        (
            "UPDATE aeon_audit SET agent = 'eve', body = replace(body, 'alice', 'eve')"
            " WHERE seq = 3",
            "hash",
        ),
    ],
)
def test_changes_made_in_the_database_are_found(url: str, change: str, reason: str) -> None:
    with AuditLog(url) as log:
        for _ in range(6):
            log.emit("decision", {"agent": "alice", "verdict": "GO"})
    assert verify(url).ok
    sql(url, change)
    r = verify(url)
    assert not r.ok
    assert r.records == 3
    assert reason in str(r.reason)


@needs_server
def test_the_four_reference_queries_return_records_that_verify(url: str) -> None:
    """By run, by agent, by tool and by verdict, as documented in the audit chain page."""
    log = AuditLog(url, key=KEY)
    gate = Gate([deny_tools(["delete_file"])], mode="enforce", audit=log)
    gate.decide(Action(tool="search", agent="planner"))
    denied = gate.decide(Action(tool="delete_file", agent="cleaner"))
    log.emit("agent.run", {"agent": "planner", "run_id": "run-1"})
    log.close()

    by_run = sql(url, "SELECT body FROM aeon_audit WHERE run_id = %s ORDER BY seq", "run-1")
    by_agent = sql(url, "SELECT body FROM aeon_audit WHERE agent = %s ORDER BY seq", "planner")
    by_tool = sql(url, "SELECT body FROM aeon_audit WHERE tool = %s ORDER BY seq", "delete_file")
    by_verdict = sql(url, "SELECT body FROM aeon_audit WHERE verdict = %s ORDER BY seq", "BLOCK")
    assert [json.loads(b)["type"] for (b,) in by_run] == ["agent.run"]
    assert [json.loads(b)["type"] for (b,) in by_agent] == ["decision", "agent.run"]
    assert [json.loads(b)["data"]["decision_id"] for (b,) in by_tool] == [denied.id]
    assert by_verdict == by_tool
    assert verify(url, keys=[KEY], require_mac=True).ok


@needs_server
def test_a_second_writer_waits_and_takes_over_without_a_fork(url: str) -> None:
    first = AuditLog(url)
    first.emit("e", {"from": 1})
    assert first.flush(10)
    second = AuditLog(url, retry_max_s=0.1)
    second.emit("e", {"from": 2})
    wait_for(lambda: second.stats.backend_errors >= 2)
    assert "another process is writing" in str(second.stats.last_error)
    first.emit("e", {"from": 1})
    first.close()
    assert second.flush(10)
    second.close()
    r = verify(url)
    assert r.ok, r.reason
    assert [x["data"].get("from") for x in read(url) if x["type"] == "e"] == [1, 1, 2]


@needs_server
def test_reading_does_not_need_the_writer_lock(url: str) -> None:
    with AuditLog(url) as log:
        log.emit("e", {})
        assert log.flush(10)
        assert verify(url).records == 1
        log.emit("e", {})
        assert log.flush(10)
    assert verify(url).records == 2


@needs_server
def test_a_chain_extended_behind_the_writer_is_not_forked(url: str) -> None:
    be = open_backend(url)
    log = AuditLog(MemoryBackend())
    for i in range(3):
        log.emit("e", {"i": i})
    assert log.flush(5)
    recs = list(log.records())
    log.close()
    be.append(recs[:2])
    with pytest.raises(BackendError, match="changed by another writer"):
        be.append(recs[:1])
    be.append(recs[2:])
    be.close()
    assert verify(url).ok


@needs_server
def test_a_role_that_can_only_insert_and_select_is_enough(url: str) -> None:
    with AuditLog(url) as log:
        log.emit("e", {})
    role = f"r_{uuid.uuid4().hex}"
    schema = sql(url, "SELECT current_schema()")[0][0]
    sql(url, f"CREATE ROLE {role}")
    try:
        sql(url, f"GRANT USAGE ON SCHEMA {schema} TO {role}")
        sql(url, f"GRANT SELECT, INSERT ON aeon_audit TO {role}")
        limited = f"{url}%20-crole%3D{role}"
        with AuditLog(limited) as log:
            log.emit("e", {})
            assert log.flush(10)
            assert log.stats.backend_errors == 0
        assert verify(limited).records == 2
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            sql(limited, "DELETE FROM aeon_audit")
    finally:
        sql(url, f"DROP OWNED BY {role}")
        sql(url, f"DROP ROLE {role}")


@needs_server
def test_a_log_emptied_under_the_writer_is_not_continued(url: str) -> None:
    log = AuditLog(url, retry_max_s=0.1)
    log.emit("e", {})
    assert log.flush(10)
    sql(url, "DELETE FROM aeon_audit")
    log.emit("e", {})
    wait_for(lambda: log.stats.backend_errors >= 1)
    assert "now empty" in str(log.stats.last_error)
    log.close(timeout=1)
    assert sql(url, "SELECT count(*) FROM aeon_audit") == [(0,)]


@needs_server
def test_a_blocked_write_is_an_outage_and_not_a_silent_wait(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(_postgres._SETTINGS, "lock_timeout", "200ms")
    with AuditLog(url) as log:
        log.emit("e", {"i": 0})
        assert log.flush(10)
        with psycopg.connect(url) as other:
            other.execute("LOCK TABLE aeon_audit IN SHARE MODE")
            log.emit("e", {"i": 1})
            wait_for(lambda: not log.healthy)
        assert log.flush(10)
    assert verify(url).ok
    assert [x["data"]["i"] for x in read(url) if x["type"] == "e"] == [0, 1]


@needs_server
def test_a_writer_ends_the_session_it_lost(url: str) -> None:
    """The server may keep a lost session, and its lock, long after the client is gone."""
    be = open_backend(url)
    assert be.head() is None
    lost, be._conn = be._conn, None  # type: ignore[attr-defined]
    with pytest.raises(BackendError, match="another process is writing"):
        be.head()
    wait_for(lambda: _head_or_error(be) is None)
    with pytest.raises(psycopg.Error):
        lost.execute("SELECT 1")
    lost.close()
    be.close()


@needs_server
def test_a_writer_does_not_end_the_session_of_another(url: str) -> None:
    first, second = open_backend(url), open_backend(url)
    second.head()
    second.close()
    first.head()
    for _ in range(2):
        with pytest.raises(BackendError, match="another process is writing"):
            second.head()
    assert first.head() is None
    first.close()
    second.close()


@needs_server
def test_the_server_is_told_to_notice_a_dead_writer(url: str) -> None:
    def shown(where: str, name: str) -> str:
        be: Any = open_backend(where)
        be.head()
        value = str(be._conn.execute(f"SHOW {name}").fetchone()[0])
        be.close()
        return value

    assert shown(url, "tcp_keepalives_idle") == "10"
    assert shown(url, "lock_timeout") == "5s"
    assert shown(url, "statement_timeout") == "1min"
    own = f"{url}%20-cstatement_timeout%3D90s"
    assert shown(own, "statement_timeout") == "90s"


def _head_or_error(be: Any) -> Any:
    try:
        return be.head()
    except BackendError as exc:
        return exc


class CuttingProxy:
    """A TCP proxy that can cut a connection when the server confirms a commit."""

    def __init__(self, host: str, port: int) -> None:
        self.target = (host, port)
        self.armed = False
        self.cuts = 0
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            server = socket.create_connection(self.target)
            for a, b, watch in ((client, server, False), (server, client, True)):
                threading.Thread(target=self._pump, args=(a, b, watch), daemon=True).start()

    def _pump(self, src: socket.socket, dst: socket.socket, watch: bool) -> None:
        try:
            while data := src.recv(65536):
                if watch and self.armed and b"COMMIT\x00" in data:
                    self.armed = False
                    self.cuts += 1
                    break  # the server has committed; the client never hears of it
                dst.sendall(data)
        except OSError:
            pass
        for s in (src, dst):
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)


@needs_server
def test_a_connection_lost_during_the_commit_neither_loses_nor_repeats(url: str) -> None:
    parts = urlsplit(url)
    proxy = CuttingProxy(parts.hostname or "127.0.0.1", parts.port or 5432)
    user = f"{parts.username}@" if parts.username else ""
    through = parts._replace(netloc=f"{user}127.0.0.1:{proxy.port}").geturl() + "&sslmode=disable"
    log = AuditLog(through, key=KEY)
    log.emit("e", {"i": 0})
    assert log.flush(10)
    proxy.armed = True
    for i in range(1, 4):
        log.emit("e", {"i": i})
    assert log.flush(15)
    log.close()
    proxy.listener.close()
    assert proxy.cuts == 1
    r = verify(url, keys=[KEY], require_mac=True)
    assert r.ok, r.reason
    assert [x["data"]["i"] for x in read(url) if x["type"] == "e"] == [0, 1, 2, 3]
    assert [x["type"] for x in read(url)].count("audit.backend_error") == 1


@needs_server
def test_the_cli_reads_a_log_in_postgres(
    url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["audit", "verify", "--file", url]) != 0
    assert "no audit log" in capsys.readouterr().err
    (tmp_path / "aeon.toml").write_text(f'[aeon]\nmode = "enforce"\naudit = "{url}"\n')
    monkeypatch.delenv("AEON_AUDIT")
    gate = build_gate(load_config())
    gate.decide(Action(tool="search", agent="planner"))
    assert gate.audit is not None
    gate.audit.close()
    assert main(["audit", "verify"]) == 0
    assert main(["audit", "tail"]) == 0
    assert "planner/search" in capsys.readouterr().out
    out = tmp_path / "log.jsonl"
    assert main(["audit", "export", "--format", "jsonl", "-o", str(out)]) == 0
    assert verify(out).ok
    capsys.readouterr()
    main(["doctor", "--json"])
    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["audit storage"]["status"] == "ok"
    assert checks["audit chain"]["status"] == "ok"
