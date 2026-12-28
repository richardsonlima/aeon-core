"""Storage backends for the audit chain: JSONL (default), SQLite, Postgres and in-memory."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol

from aeon.audit.chain import Entry, ParseFailure, decode_record, parse_jsonl

POSTGRES_SCHEMES = ("postgresql://", "postgres://")


class BackendError(RuntimeError):
    """An audit backend cannot be used as configured, or cannot be read."""


class Backend(Protocol):
    """Append-only storage. Only the audit writer thread calls ``append``.

    A backend whose ``append`` can fail after the records were stored (a connection lost
    during the commit) also has ``holds(seq, hash) -> bool``. The log calls it before it
    sends the same events again.
    """

    def head(self) -> tuple[int, str] | None:
        """Return ``(seq, hash)`` of the last stored record, or ``None`` if empty."""
        ...

    def append(self, records: list[dict[str, Any]]) -> None:
        """Store ``records`` in order. Must be all-or-nothing from the caller's view."""
        ...

    def entries(self) -> Iterator[Entry]:
        """Yield ``(line number, record)`` for each stored record, oldest first."""
        ...

    def close(self) -> None:
        """Release any open handle. Safe to call more than once."""
        ...

    @property
    def location(self) -> str:
        """Human-readable place the records live (a path, ``sqlite:<path>`` or ``memory``)."""
        ...


class MemoryBackend:
    """Keeps records in a list. For tests and ephemeral gates; nothing is persisted."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    @property
    def location(self) -> str:
        """Always ``"memory"``."""
        return "memory"

    def head(self) -> tuple[int, str] | None:
        """Return ``(seq, hash)`` of the last record, or ``None`` if empty."""
        with self._lock:
            return (self.records[-1]["seq"], self.records[-1]["hash"]) if self.records else None

    def last_record(self) -> dict[str, Any] | None:
        """Return the last record, or ``None`` if empty."""
        with self._lock:
            return dict(self.records[-1]) if self.records else None

    def append(self, records: list[dict[str, Any]]) -> None:
        """Store a JSON-normalised copy of each record."""
        with self._lock:
            self.records.extend(json.loads(json.dumps(r, default=str)) for r in records)

    def entries(self) -> Iterator[Entry]:
        """Yield a snapshot of the records, numbered from 1."""
        with self._lock:
            snapshot = list(self.records)
        yield from enumerate(snapshot, start=1)

    def close(self) -> None:
        """Do nothing; there is no handle to release."""
        pass


class JsonlBackend:
    """One JSON record per line. ``fsync=True`` makes each batch durable before returning."""

    def __init__(self, path: str | os.PathLike[str], *, fsync: bool = False) -> None:
        self.path = Path(path)
        self.fsync = fsync
        self._fh: Any = None

    @property
    def location(self) -> str:
        """The file path as a string."""
        return str(self.path)

    def head(self) -> tuple[int, str] | None:
        """Return ``(seq, hash)`` from the last line of the file, or ``None``.

        Raises:
            RuntimeError: The last line is not a valid record (the file was edited or truncated).
        """
        if not self.path.exists() or self.path.stat().st_size == 0:
            return None
        last = _last_line(self.path)
        if last is None:
            return None
        try:
            rec = json.loads(last)
            return int(rec["seq"]), str(rec["hash"])
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise RuntimeError(
                f"cannot append to {self.path}: last line is not a valid record ({exc}); "
                "run `aeon audit verify` to find the damage"
            ) from exc

    def last_record(self) -> dict[str, Any] | None:
        """Return the record on the last line, or ``None`` if empty or unreadable."""
        if not self.path.exists() or self.path.stat().st_size == 0:
            return None
        last = _last_line(self.path)
        try:
            rec = json.loads(last) if last else None
        except (ValueError, RecursionError):
            return None
        return rec if isinstance(rec, dict) else None

    def append(self, records: list[dict[str, Any]]) -> None:
        """Append one line per record, flushing (and fsyncing if enabled) before returning."""
        if self._fh is None:
            self._open()
        data = "".join(
            json.dumps(r, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
            for r in records
        )
        start = self._fh.tell()
        try:
            self._fh.write(data)
            self._fh.flush()
            if self.fsync:
                os.fsync(self._fh.fileno())
        except BaseException:
            # all-or-nothing: drop a partial or unsynced batch so a retry cannot duplicate it
            with contextlib.suppress(OSError):
                self._fh.seek(start)
                self._fh.truncate(start)
                self._fh.flush()
            raise

    def _open(self) -> None:
        """Open for append (created 0600) and terminate a last line that lacks a newline."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        fh = os.fdopen(fd, "a+", encoding="utf-8")
        size = fh.seek(0, os.SEEK_END)
        if size:
            with open(self.path, "rb") as raw:
                raw.seek(size - 1)
                last = raw.read(1)
            if last != b"\n":
                fh.write("\n")
                fh.flush()
        self._fh = fh

    def entries(self) -> Iterator[Entry]:
        """Yield each line of the file as a record or a ``ParseFailure``."""
        if not self.path.exists():
            return
        with open(self.path, encoding="utf-8", errors="replace") as fh:
            yield from parse_jsonl(fh)

    def close(self) -> None:
        """Close the file handle if one is open."""
        if self._fh is not None:
            with contextlib.suppress(OSError):
                self._fh.close()
            self._fh = None


def _last_line(path: Path) -> str | None:
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        block = 4096
        buf = b""
        pos = end
        while pos > 0:
            step = min(block, pos)
            pos -= step
            fh.seek(pos)
            buf = fh.read(step) + buf
            lines = buf.rstrip(b"\n").split(b"\n")
            if len(lines) > 1 or pos == 0:
                last = lines[-1].strip()
                return last.decode("utf-8", errors="replace") if last else None
    return None


class SqliteBackend:
    """Records in a single table. The chain is still verified from the stored JSON."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    @property
    def location(self) -> str:
        """``sqlite:`` followed by the database path."""
        return f"sqlite:{self.path}"

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY, hash TEXT NOT NULL, "
                "body TEXT NOT NULL)"
            )
            conn.commit()
            self._conn = conn
        return self._conn

    def head(self) -> tuple[int, str] | None:
        """Return ``(seq, hash)`` of the highest ``seq`` row, or ``None`` if empty."""
        with self._lock:
            row = (
                self._db()
                .execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1")
                .fetchone()
            )
        return (int(row[0]), str(row[1])) if row else None

    def last_record(self) -> dict[str, Any] | None:
        """Return the record with the highest ``seq``, or ``None`` if empty or unreadable."""
        with self._lock:
            row = self._db().execute("SELECT body FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        try:
            rec = json.loads(row[0]) if row else None
        except (ValueError, RecursionError):
            return None
        return rec if isinstance(rec, dict) else None

    def append(self, records: list[dict[str, Any]]) -> None:
        """Insert the records in one transaction."""
        rows = [
            (r["seq"], r["hash"], json.dumps(r, ensure_ascii=False, default=str)) for r in records
        ]
        with self._lock:
            db = self._db()
            with db:
                db.executemany("INSERT INTO audit (seq, hash, body) VALUES (?, ?, ?)", rows)

    def entries(self) -> Iterator[Entry]:
        """Yield stored records in ``seq`` order, or a ``ParseFailure`` for an undecodable row."""
        if not self.path.exists():
            return
        with self._lock:
            rows = self._db().execute("SELECT seq, hash, body FROM audit ORDER BY seq").fetchall()
        for i, (seq, record_hash, body) in enumerate(rows, start=1):
            rec = decode_record(body)
            if isinstance(rec, dict) and (rec.get("seq"), rec.get("hash")) != (seq, record_hash):
                # the next append continues from the columns
                rec = ParseFailure(f"the seq or hash column of row {i} does not match its record")
            yield i, rec

    def close(self) -> None:
        """Close the connection if one is open."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


def open_backend(spec: str | os.PathLike[str], *, fsync: bool = False) -> Backend:
    """Open ``memory``, ``sqlite:<path>``, a ``.db``/``.sqlite`` path, a JSONL path or a URL.

    A ``postgresql://`` URL needs the ``postgres`` extra and must not contain a password.

    Raises:
        BackendError: The URL is refused, or the extra is not installed.
    """
    s = str(spec)
    if s.startswith(POSTGRES_SCHEMES):
        from aeon.audit._postgres import PostgresBackend

        return PostgresBackend(s)
    if s == "memory":
        return MemoryBackend()
    if s.startswith("sqlite:"):
        return SqliteBackend(s[len("sqlite:") :])
    if s.endswith((".db", ".sqlite", ".sqlite3")):
        return SqliteBackend(s)
    return JsonlBackend(s, fsync=fsync)
