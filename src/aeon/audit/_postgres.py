r"""Postgres storage for the audit chain. Needs the ``postgres`` extra (psycopg 3).

The record is stored as the exact JSON text that was sealed, never as ``jsonb``, which
rewrites numbers and rejects ``\u0000``. A few fields are copied to columns of their own so
that they can be indexed and queried; reading checks the copies against the record.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator, Mapping
from typing import Any

from aeon.audit.backends import BackendError
from aeon.audit.chain import GENESIS, Entry, ParseFailure

TABLE = "aeon_audit"
COLUMNS = ("ts", "type", "agent", "tool", "verdict", "run_id", "chain_id", "decision_id")
_INDEXED = COLUMNS[2:]
_WIDTH = 200  # a b-tree entry has a size limit, and a long name must not stop the log
_LOCK_CLASS = 0x41454F4E  # "AEON"; the second lock key is the table's oid

_LOCK = f"SELECT pg_try_advisory_lock({_LOCK_CLASS}, to_regclass('{TABLE}')::oid::int)"
# ends the session this process lost, if it is the one that still holds the lock
_END_LOST = (
    "SELECT pg_terminate_backend(l.pid) FROM pg_locks l JOIN pg_stat_activity a USING (pid) "  # noqa: S608
    f"WHERE l.locktype = 'advisory' AND l.classid = {_LOCK_CLASS} "
    f"AND l.objid = to_regclass('{TABLE}')::oid AND l.pid = %s AND a.backend_start = %s"
)
_SESSION = "SELECT pid, backend_start FROM pg_stat_activity WHERE pid = pg_backend_pid()"
# The server must notice a writer whose host is gone, or its lock would outlive it for
# hours; and a statement that waits on a lock must fail, or the outage would go unnoticed.
# Neither timeout bounds a commit that waits for a synchronous replica.
_SETTINGS = {
    "tcp_keepalives_idle": "10",
    "tcp_keepalives_interval": "5",
    "tcp_keepalives_count": "3",
    "statement_timeout": "60s",
    "lock_timeout": "5s",
}
# a value set in the URL, for the role, for the database or in the server's file wins
_SET = "SELECT set_config(name, %s, false) FROM pg_settings WHERE name = %s AND source = 'default'"
_HEAD = f"SELECT seq, hash, body FROM {TABLE} ORDER BY seq DESC LIMIT 1"  # noqa: S608
_SCAN = f"SELECT body, seq, hash, {', '.join(COLUMNS)} FROM {TABLE} ORDER BY seq"  # noqa: S608
_HOLDS = f"SELECT 1 FROM {TABLE} WHERE seq = %s AND hash = %s"  # noqa: S608
# COPY, not INSERT: a row at a time could not keep up with a busy gate
_COPY = f"COPY {TABLE} (body, seq, hash, {', '.join(COLUMNS)}) FROM STDIN"


def _driver() -> Any:
    try:
        import psycopg
    except ImportError as exc:
        raise BackendError(
            f"a postgresql:// audit log needs psycopg: pip install 'aeon-core[postgres]' ({exc})"
        ) from None
    return psycopg


def _check_url(url: str) -> dict[str, Any]:
    """Return the connection parameters of ``url``; refuse one that carries a secret.

    The URL is written to status pages, reports and error messages. No message raised here
    repeats it.
    """
    psycopg = _driver()
    # an unescaped "/" in a password moves the rest of it, and the "@", past the host
    _host, _, rest = url.partition("://")[2].partition("/")
    if "@" in rest or "@" in url.partition("?")[2]:
        raise BackendError(
            "the audit log's postgresql:// URL has an '@' after the host; write %40 if it "
            "belongs there, and keep passwords out of the URL"
        )
    try:
        params: dict[str, Any] = psycopg.conninfo.conninfo_to_dict(url)
    except psycopg.Error:
        raise BackendError("the audit log's postgresql:// URL is not valid") from None
    if not all(p.isdigit() for p in str(params.get("port") or "0").split(",") if p):
        raise BackendError("the port in the audit log's postgresql:// URL is not a number")
    if any("password" in k or "secret" in k for k in params):
        raise BackendError(
            "the audit log's postgresql:// URL must not contain a password; "
            "set PGPASSWORD or use a ~/.pgpass file"
        )
    return params


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    clean = value[:_WIDTH].replace("\x00", "\ufffd")
    return clean.encode("utf-8", "replace").decode("utf-8")


def _row(rec: Mapping[str, Any]) -> tuple[Any, ...]:
    """The values stored next to ``rec``: ``seq``, ``hash`` and ``COLUMNS``."""
    raw = rec.get("data")
    data: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    own = (_text(rec.get("ts")), _text(rec.get("type")))
    return (rec.get("seq"), rec.get("hash"), *own, *(_text(data.get(k)) for k in _INDEXED))


def _parse(row_number: int, row: tuple[Any, ...]) -> dict[str, Any] | ParseFailure:
    try:
        rec = json.loads(row[0])
    except (ValueError, RecursionError) as exc:  # a number too long or nesting too deep, too
        return ParseFailure(f"invalid JSON in row {row_number}: {exc}")
    if not isinstance(rec, dict):
        return ParseFailure("record is not a JSON object")
    for name, stored, sealed in zip(("seq", "hash", *COLUMNS), row[1:], _row(rec), strict=True):
        if stored != sealed:
            return ParseFailure(f"column {name} of row {row_number} does not match its record")
    return rec


class PostgresBackend:
    """Records in the table ``aeon_audit`` of the schema the connection resolves to.

    The writer holds a session advisory lock on the table, so a second writer is refused
    instead of forking the chain. Reading opens a connection of its own and takes no lock.
    """

    def __init__(self, url: str) -> None:
        params = _check_url(url)
        self._url = url
        self._options: dict[str, Any] = {
            "client_encoding": "utf8",
            "autocommit": True,
            "prepare_threshold": None,
        }
        # a dead server must not hold the writer thread for the TCP default of minutes
        defaults = {"connect_timeout": 5, "keepalives_idle": 10, "tcp_user_timeout": 10_000}
        self._options.update({k: v for k, v in defaults.items() if k not in params})
        if "PGCONNECT_TIMEOUT" in os.environ:
            self._options.pop("connect_timeout", None)
        self._conn: Any = None
        self._session: tuple[Any, ...] | None = None
        self._lock = threading.Lock()

    @property
    def location(self) -> str:
        """The connection URL, which never holds a password."""
        return self._url

    def _connect(self) -> Any:
        conn = _driver().connect(self._url, **self._options)
        encoding = conn.info.parameter_status("server_encoding")
        if encoding != "UTF8":
            conn.close()
            raise BackendError(f"the audit database must use UTF8, not {encoding}")
        return conn

    def _writer(self) -> Any:
        """The writer's connection: table in place, advisory lock held."""
        if self._conn is not None and not self._conn.closed:
            return self._conn
        conn = self._connect()
        try:
            if not _table_exists(conn):  # not IF NOT EXISTS: that needs CREATE even if it does
                _create(conn)
            for name, value in _SETTINGS.items():
                conn.execute(_SET, (value, name))
            if not conn.execute(_LOCK).fetchone()[0]:
                if self._session is not None:
                    conn.execute(_END_LOST, self._session)
                raise BackendError(
                    f"another process is writing to the audit log at {self._url}; "
                    "use one writer per table (a schema for each process)"
                )
        except BaseException:
            conn.close()
            raise
        self._session = conn.execute(_SESSION).fetchone()
        self._conn = conn
        return conn

    def _drop(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def head(self) -> tuple[int, str] | None:
        """Return ``(seq, hash)`` of the last record, or ``None``. Takes the writer's lock."""
        with self._lock:
            row = self._writer().execute(_HEAD).fetchone()
        return (int(row[0]), str(row[1])) if row else None

    def last_record(self) -> dict[str, Any] | None:
        """Return the record with the highest ``seq``, or ``None`` if empty or unreadable."""
        with self._lock:
            row = self._writer().execute(_HEAD).fetchone()
        try:
            rec = json.loads(row[2]) if row else None
        except (ValueError, RecursionError):
            return None
        return rec if isinstance(rec, dict) else None

    def append(self, records: list[dict[str, Any]]) -> None:
        """Insert the records in one transaction, if they extend the stored chain.

        After an error the batch may still have been stored, when the connection was lost
        during the commit: ask ``holds`` before sending the events again.
        """
        # the columns come from the text, as a reader will derive them
        bodies = [json.dumps(r, default=str) for r in records]
        rows = [(body, *_row(json.loads(body))) for body in bodies]
        with self._lock:
            conn = self._writer()
            try:
                with conn.transaction(), conn.cursor() as cur:
                    last = cur.execute(_HEAD).fetchone()
                    if (last[1] if last else GENESIS) != records[0]["prev"]:
                        at = f"seq {last[0]}" if last else "empty"
                        raise BackendError(
                            f"the audit log at {self._url} was changed by another writer "
                            f"(now {at}); restart this process to continue it"
                        )
                    with cur.copy(_COPY) as copy:
                        for row in rows:
                            copy.write_row(row)
            except BaseException:
                self._drop()  # the next attempt starts clean, on the current primary
                raise

    def holds(self, seq: int, record_hash: str) -> bool:
        """Whether this record is stored.

        It answers under the writer's lock, which the server frees only when the session of
        a failed append is over, so a late commit cannot change the answer.
        """
        with self._lock:
            return self._writer().execute(_HOLDS, (seq, record_hash)).fetchone() is not None

    def entries(self) -> Iterator[Entry]:
        """Yield the records in ``seq`` order from one snapshot, without loading them all.

        A row whose columns do not match its record is a ``ParseFailure``.

        Raises:
            BackendError: The server cannot be reached or refuses the query.
        """
        psycopg = _driver()
        try:
            conn = self._connect()
            try:
                if not _table_exists(conn):
                    return
                with conn.transaction(), conn.cursor(name="aeon_audit_read") as cur:
                    cur.itersize = 1000
                    for i, row in enumerate(cur.execute(_SCAN), start=1):
                        yield i, _parse(i, row)
            finally:
                conn.close()
        except psycopg.Error as exc:
            raise BackendError(f"cannot read the audit log at {self._url}: {exc}") from exc

    def close(self) -> None:
        """Close the writer's connection, which frees its lock."""
        with self._lock:
            self._drop()


def _table_exists(conn: Any) -> bool:
    return conn.execute(f"SELECT to_regclass('{TABLE}')").fetchone()[0] is not None


def _create(conn: Any) -> None:
    with conn.transaction():
        columns = ", ".join(f"{c} TEXT" for c in COLUMNS)
        conn.execute(
            f"CREATE TABLE {TABLE} (seq BIGINT PRIMARY KEY, hash TEXT NOT NULL, {columns}, "
            "body TEXT NOT NULL)"
        )
        for column in _INDEXED:
            conn.execute(f"CREATE INDEX {TABLE}_{column} ON {TABLE} ({column}, seq)")
