"""The asynchronous audit log.

``emit`` only stamps the event and puts it on a bounded queue, so the decision path never
waits on storage. A single writer thread seals records into the hash chain and appends
them to the backend. If the backend fails, records stay pending (bounded) and the writer
retries with backoff; when it recovers it first writes an ``audit.backend_error`` record,
so the outage itself is part of the chain. If the backend cannot tell whether a failed
batch was stored, the writer asks it before sending the events again. Events that do not
fit in the queue are counted and reported in an ``audit.gap`` record.

With a ``key``, every record carries an HMAC of its hash (see ``aeon.audit.chain``) and
``v: 2``; with neither a key nor an anchor, records keep the version 1 shape. A new
keyed or anchored log starts with an ``audit.open`` record that names it (``log_id``). If
the log was sealed with a key and is reopened without one, an ``audit.key_missing``
record says so. With an ``anchor`` callback, a checkpoint ``{log_id, seq, head, ts[, kid,
mac]}`` is handed to it every ``anchor_every`` records and on ``close``, from a thread of
its own, so a slow destination never stalls the writer.
"""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aeon._util import utc_now_iso
from aeon.audit.backends import Backend, open_backend
from aeon.audit.chain import (
    GENESIS,
    VERSION,
    VerifyReport,
    check_key,
    make_anchor,
    seal,
    verify_records,
)

logger = logging.getLogger(__name__)


@dataclass
class AuditStats:
    """Counters for the audit writer. Latencies are in milliseconds."""

    emitted: int = 0
    written: int = 0
    dropped: int = 0
    backend_errors: int = 0
    last_error: str | None = None
    lag_ms_last: float = 0.0
    lag_ms_max: float = 0.0
    lag_samples: deque[float] = field(default_factory=lambda: deque(maxlen=10_000))

    def to_dict(self) -> dict[str, Any]:
        """Return the counters as a dict, with latencies rounded to 4 decimals."""
        return {
            "emitted": self.emitted,
            "written": self.written,
            "dropped": self.dropped,
            "backend_errors": self.backend_errors,
            "last_error": self.last_error,
            "lag_ms_last": round(self.lag_ms_last, 4),
            "lag_ms_max": round(self.lag_ms_max, 4),
        }


@dataclass
class _Batch:
    """An append that failed on a backend that may have stored it all the same."""

    events: list[tuple[float, str, str, dict[str, Any]]]
    sealed: list[dict[str, Any]]
    dropped: int
    after: tuple[int, str, bytes | None, str | None]


_STOP = object()
RESERVED = frozenset({"audit.open", "audit.key_rotated", "audit.key_missing"})
Anchor = Callable[[dict[str, Any]], None]


class _Rotation(dict[str, Any]):
    """Payload of an ``audit.key_rotated`` event; carries the new key, never written.

    ``from_kid`` is filled in by the writer when it seals the record, so rotations
    queued back to back each name the key that was really active.
    """

    def __init__(self, to_kid: str, key: bytes) -> None:
        super().__init__(from_kid=None, to_kid=to_kid)
        self.key = key


def load_key(path: str | os.PathLike[str]) -> bytes:
    """Read an audit key file: hex text (64 hex chars for 32 bytes), surrounding blanks ignored.

    Raises:
        ValueError: The file is not hex, or the key is shorter than 16 bytes.
    """
    text = Path(path).read_text(encoding="utf-8").strip()
    try:
        key = bytes.fromhex(text)
    except ValueError as exc:
        raise ValueError(f"{path}: audit key file must hold the key as hex") from exc
    check_key(key)
    return key


def write_key(path: str | os.PathLike[str]) -> bytes:
    """Create a new random 32-byte audit key file (mode 0600). Refuses to overwrite.

    Raises:
        FileExistsError: ``path`` already exists.
    """
    key = os.urandom(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key.hex() + "\n")
    except BaseException:
        with contextlib.suppress(OSError):  # never leave an empty or partial key behind
            os.unlink(path)
        raise
    return key


class AuditLog:
    """Append-only, hash-chained, written off the decision path by one background thread."""

    def __init__(
        self,
        backend: Backend | str | os.PathLike[str] = ".aeon/audit.jsonl",
        *,
        maxsize: int = 10_000,
        batch: int = 256,
        retry_max_s: float = 5.0,
        fsync: bool = False,
        key: bytes | None = None,
        key_id: str | None = None,
        require_key: bool = False,
        anchor: Anchor | None = None,
        anchor_every: int = 0,
    ) -> None:
        """Open the log and start its writer thread.

        Args:
            backend: A ``Backend``, or a spec for ``open_backend``.
            maxsize: Queue bound; events past it are dropped and counted.
            batch: Records sealed per backend append.
            retry_max_s: Longest wait between retries while the backend fails.
            fsync: Make each JSONL batch durable before it counts as written.
            key: Audit key (at least 16 bytes). Every record gets an HMAC of its hash.
            key_id: Id written as ``kid``; defaults to a digest of the key.
            require_key: Refuse to start without a key.
            anchor: Called with each checkpoint, from a separate thread.
            anchor_every: Checkpoint after this many records (0: only on ``close``).

        Raises:
            ValueError: ``require_key`` without a key, an invalid key or key id, or a
                negative ``anchor_every``.
        """
        if require_key and key is None:
            raise ValueError("require_key=True but no audit key was given")
        if anchor_every < 0:
            raise ValueError("anchor_every must be >= 0")
        self._key = key
        self._kid = check_key(key, key_id) if key is not None else None
        # an unkeyed, unanchored log keeps the version 1 shape: anyone who can write the
        # file can rebuild it, so the version marker would protect nothing there
        self._version = VERSION if key is not None or anchor is not None else None
        self.backend: Backend = (
            open_backend(backend, fsync=fsync)
            if isinstance(backend, (str, os.PathLike))
            else backend
        )
        self.stats = AuditStats()
        self._q: queue.Queue[Any] = queue.Queue(maxsize=maxsize)
        self._pending: list[tuple[float, str, str, dict[str, Any]]] = []
        self._reported_dropped = 0
        self._abandoned = False
        self._pending_max = maxsize
        self._batch = batch
        self._retry_max = retry_max_s
        self._seq: int | None = None
        self._prev = GENESIS
        self._unflushed = 0
        self._cond = threading.Condition()
        self._lock = threading.Lock()
        self._closed = False
        self._outage: dict[str, Any] | None = None
        self._unsure: _Batch | None = None
        self._opening: dict[str, Any] | None = None
        self._key_missing: dict[str, Any] | None = None
        self.log_id: str | None = None
        self._anchor = anchor
        self._anchor_every = anchor_every
        self._since_anchor = 0
        self.last_anchor: dict[str, Any] | None = None
        """The last checkpoint handed to the anchor thread, delivered or not."""
        self._last_seq = -1  # seq of the last checkpoint queued, and of the last delivered
        self._delivered_seq = -1
        self._anchor_q: queue.Queue[Any] = queue.Queue(maxsize=64)
        self._anchor_thread: threading.Thread | None = None
        if anchor is not None:
            self._anchor_thread = threading.Thread(
                target=self._run_anchor, name="aeon-audit-anchor", daemon=True
            )
            self._anchor_thread.start()
        self._thread = threading.Thread(target=self._run, name="aeon-audit", daemon=True)
        self._thread.start()

    @property
    def key_id(self) -> str | None:
        """Id of the key that seals new records, or ``None`` when the log has no key."""
        return self._kid

    # -- decision-path side --------------------------------------------------------------

    def emit(self, kind: str, data: Mapping[str, Any]) -> None:
        """Queue an event. Never blocks; a full queue drops the event and counts it.

        Raises:
            ValueError: ``kind`` is one the log writes itself (``audit.open``,
                ``audit.key_rotated``, ``audit.key_missing``).
        """
        if kind in RESERVED:
            raise ValueError(f"{kind!r} is written by the audit log itself")
        self._put(kind, dict(data))

    def rotate_key(self, key: bytes, key_id: str | None = None) -> str:
        """Switch to a new key, in order with the events already emitted.

        An ``audit.key_rotated`` record sealed with the old key names the new one; every
        later record is sealed with the new key. Returns the new key id.

        Raises:
            ValueError: The log has no key, or the new key or id is invalid.
            RuntimeError: The log is closed or its queue is full; the old key stays active.
        """
        if self._key is None:
            raise ValueError("this audit log has no key to rotate; pass key= when opening it")
        new_kid = check_key(key, key_id)
        if new_kid == self._kid:
            raise ValueError(f"the new key id {new_kid!r} is the active one; pick another")
        if not self._put("audit.key_rotated", _Rotation(new_kid, key)):
            raise RuntimeError("key rotation was not queued (log closed or queue full)")
        return new_kid

    def _put(self, kind: str, data: dict[str, Any]) -> bool:
        if self._closed:
            self.stats.dropped += 1
            return False
        item = (time.perf_counter(), utc_now_iso(), kind, data)
        with self._lock:  # count before queueing so the writer can never settle it first
            self._unflushed += 1
            self.stats.emitted += 1
        try:
            self._q.put_nowait(item)
        except queue.Full:
            with self._lock:
                self._unflushed -= 1
                self.stats.emitted -= 1
                self.stats.dropped += 1
            return False
        return True

    # -- writer thread -------------------------------------------------------------------

    def _init_head(self) -> None:
        # read everything first: a backend error here must leave the head unset, so the
        # next attempt starts over instead of skipping the checks below
        head = self.backend.head()
        if head is None:
            if self._key is not None or self._anchor is not None:
                self.log_id = uuid.uuid4().hex
                self._opening = {"log_id": self.log_id}
            self._seq, self._prev = 0, GENESIS
            return
        last = _last_record(self.backend)
        log_id = _first_log_id(self.backend) if self._anchor is not None else None
        last_kid = last.get("kid") if last is not None else None
        if last is not None and last.get("v") == VERSION:
            # a version 2 log stays version 2, keyed or not, so no reader sees a downgrade
            self._version = VERSION
        if last_kid is not None and self._key is None:
            logger.error(
                "audit log %s was sealed with key %r but no key was loaded; records are "
                "written without a MAC and strict verification will fail",
                self.backend.location,
                last_kid,
            )
            self._key_missing = {"last_kid": last_kid}
        elif last_kid is not None and last_kid != self._kid:
            logger.warning(
                "audit log %s was sealed with key %r, now %r without rotate_key; strict "
                "verification will fail at seq %s",
                self.backend.location,
                last_kid,
                self._kid,
                head[0] + 1,
            )
        self.log_id = log_id
        self._seq, self._prev = head[0] + 1, head[1]

    def _seal(self, ts: str, kind: str, data: Mapping[str, Any]) -> dict[str, Any]:
        if self._seq is None:
            raise RuntimeError("audit chain head was not initialised")
        if isinstance(data, _Rotation):
            data["from_kid"] = self._kid
        try:
            rec = seal(
                self._seq,
                ts,
                kind,
                dict(data),
                self._prev,
                version=self._version,
                key=self._key,
                kid=self._kid,
            )
        except (TypeError, ValueError, RecursionError):
            # keep the chain moving: record that the event could not be serialised
            safe = {"unserialisable": True, "repr": repr(data)[:2000]}
            rec = seal(
                self._seq,
                ts,
                kind,
                safe,
                self._prev,
                version=self._version,
                key=self._key,
                kid=self._kid,
            )
        if isinstance(data, _Rotation):
            self._key, self._kid = data.key, data["to_kid"]
        self._seq += 1
        self._prev = rec["hash"]
        return rec

    def _collect(self, stopping: bool) -> bool:
        """Move queued events into ``_pending``; return whether the stop sentinel was seen."""
        if not stopping:
            try:
                first = self._q.get(timeout=0.05 if self._pending else 0.25)
            except queue.Empty:
                first = None
            if first is _STOP:
                stopping = True
            elif first is not None:
                self._pending.append(first)
        while len(self._pending) < self._batch * 4:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            if item is _STOP:
                stopping = True
                break
            self._pending.append(item)
        return stopping

    def _run(self) -> None:
        backoff = 0.05
        stopping = False
        while True:
            if self._abandoned:
                self.backend.close()
                return
            stopping = self._collect(stopping)
            if not self._pending:
                if stopping:
                    return
                continue
            if self._write():
                backoff = 0.05
                continue
            if stopping and backoff >= self._retry_max:
                return  # give up on shutdown; pending events are lost and were counted
            time.sleep(backoff)
            backoff = min(backoff * 2, self._retry_max)

    def _write(self) -> bool:
        """Seal pending events and append them. On failure nothing is consumed."""
        try:
            self._confirm()
            if self._seq is None:
                self._init_head()
        except Exception as exc:
            self._fail(exc)
            return False
        if self._seq is None:
            raise RuntimeError("audit chain head was not initialised")
        seq0, prev0, key0, kid0 = self._seq, self._prev, self._key, self._kid
        events = self._pending[: self._batch]
        with self._lock:
            dropped = self.stats.dropped
        sealed = self._own_records(dropped, events[0][1] if events else None)
        sealed.extend(self._seal(ts, type_, data) for (_t0, ts, type_, data) in events)
        try:
            self.backend.append(sealed)
        except Exception as exc:
            if callable(getattr(self.backend, "holds", None)):
                after = (self._seq, self._prev, self._key, self._kid)
                self._unsure = _Batch(events, sealed, dropped, after)
            self._seq, self._prev, self._key, self._kid = seq0, prev0, key0, kid0
            self._fail(exc)
            return False

        del self._pending[: len(events)]
        if self._outage is not None:
            logger.warning("audit backend %s recovered", self.backend.location)
        self._outage = None
        self._stored(events, sealed, dropped)
        self._settle(len(events))
        return True

    def _confirm(self) -> None:
        """Settle a batch whose append failed: if it was stored, do not send it again.

        The outage stays open, so the next append still records it.
        """
        batch = self._unsure
        if batch is None:
            return
        last = batch.sealed[-1]
        if self.backend.holds(last["seq"], last["hash"]):  # type: ignore[attr-defined]
            self._seq, self._prev, self._key, self._kid = batch.after
            ids = {id(e) for e in batch.events}
            kept = [e for e in self._pending if id(e) not in ids]
            waiting = len(self._pending) - len(kept)
            self._pending = kept
            with self._lock:  # the ones dropped while in doubt were stored after all
                self.stats.dropped -= len(batch.events) - waiting
            self._stored(batch.events, batch.sealed, batch.dropped)
            self._settle(waiting)
        self._unsure = None

    def _stored(
        self,
        events: list[tuple[float, str, str, dict[str, Any]]],
        sealed: list[dict[str, Any]],
        dropped: int,
    ) -> None:
        """Account for a batch that is in the backend."""
        self._opening = self._key_missing = None
        self._reported_dropped = dropped
        now = time.perf_counter()
        with self._lock:
            for t0, *_ in events:
                lag = (now - t0) * 1e3
                self.stats.lag_samples.append(lag)
                self.stats.lag_ms_last = lag
                self.stats.lag_ms_max = max(self.stats.lag_ms_max, lag)
            self.stats.written += len(sealed)
        # anchor errors do not count, or a failing destination would feed itself
        self._since_anchor += sum(r["type"] != "audit.anchor_error" for r in sealed)
        if self._anchor_every and self._since_anchor >= self._anchor_every:
            self._checkpoint()

    # -- anchors -------------------------------------------------------------------------

    def _checkpoint(self) -> None:
        """Queue a checkpoint of the current head for the anchor thread (writer side)."""
        if self._anchor is None or self._seq is None or self._seq == 0:
            return
        self._since_anchor = 0
        cp = make_anchor(
            self.log_id, self._seq - 1, self._prev, utc_now_iso(), key=self._key, kid=self._kid
        )
        self.last_anchor = dict(cp)
        self._last_seq = int(cp["seq"])
        try:
            self._anchor_q.put_nowait(cp)
        except queue.Full:  # the destination is stuck: say so in the chain
            self._anchor_error(cp, "anchor queue full; checkpoint skipped")

    def _anchor_error(self, cp: Mapping[str, Any], err: str) -> None:
        logger.error("audit anchor at seq %s failed: %s", cp.get("seq"), err)
        if not self._closed:
            self._put("audit.anchor_error", {"seq": cp.get("seq"), "error": err[:500]})

    def _run_anchor(self) -> None:
        while True:
            cp = self._anchor_q.get()
            if cp is _STOP or self._anchor is None:
                return
            try:
                self._anchor(dict(cp))
                self._delivered_seq = int(cp["seq"])
            except Exception as exc:
                # only the type: the message of a failed upload can carry a URL or a token
                logger.warning("audit anchor callback failed: %s", type(exc).__name__)
                self._anchor_error(cp, type(exc).__name__)

    def _own_records(self, dropped: int, first_ts: str | None) -> list[dict[str, Any]]:
        """Seal the records the log writes about itself, ahead of the pending events."""
        own: list[tuple[str, Mapping[str, Any]]] = []
        now = utc_now_iso()
        # opening records take the first event's time so they do not look out of order
        opened = min(first_ts, now) if first_ts is not None else now
        sealed: list[dict[str, Any]] = []
        if self._opening is not None:
            sealed.append(self._seal(opened, "audit.open", self._opening))
        if self._key_missing is not None:
            sealed.append(self._seal(opened, "audit.key_missing", self._key_missing))
        if self._outage is not None:
            own.append(("audit.backend_error", self._outage))
        if dropped > self._reported_dropped:
            gap = {"dropped_total": dropped, "reason": "queue full; events were not recorded"}
            own.append(("audit.gap", gap))
        return sealed + [self._seal(now, kind, data) for kind, data in own]

    def _fail(self, exc: Exception) -> None:
        err = f"{type(exc).__name__}: {exc}"
        if self._outage is None:
            logger.warning(
                "audit backend %s failed; holding records and retrying: %s",
                self.backend.location,
                err,
            )
        with self._lock:
            self.stats.backend_errors += 1
            self.stats.last_error = err
        if self._outage is None:
            self._outage = {"first_error": err, "since": utc_now_iso(), "failures": 0}
        self._outage["failures"] += 1
        self._outage["last_error"] = err
        overflow = len(self._pending) - self._pending_max
        if overflow > 0:  # bound memory while the backend is down: drop the oldest
            kept = [it for it in self._pending[:overflow] if isinstance(it[3], _Rotation)]
            self._pending[:overflow] = kept  # a key rotation is never dropped
            lost = overflow - len(kept)
            with self._lock:
                self.stats.dropped += lost
            self._settle(lost)

    def _settle(self, n: int) -> None:
        with self._cond:
            with self._lock:
                self._unflushed = max(0, self._unflushed - n)
            self._cond.notify_all()

    # -- control -------------------------------------------------------------------------

    @property
    def healthy(self) -> bool:
        """Whether the backend is accepting writes (no outage in progress)."""
        return self._outage is None

    @property
    def pending(self) -> int:
        """Number of emitted events not yet durable."""
        return self._unflushed

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until everything emitted so far is durable. Returns False on timeout."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._unflushed > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(min(remaining, 0.05))
        return True

    def close(self, timeout: float = 5.0) -> None:
        """Stop the writer and wait up to ``timeout`` seconds for it to finish.

        Events still unwritten afterwards are counted as dropped. Safe to call more than once.
        """
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(queue.Full):
            self._q.put(_STOP, timeout=timeout)
        self._thread.join(timeout)
        alive = self._thread.is_alive()
        self._abandoned = alive  # a writer still retrying stops before its next write
        if self._anchor_thread is not None:
            if not alive and self._since_anchor:
                self._checkpoint()
            with contextlib.suppress(queue.Full):
                self._anchor_q.put(_STOP, timeout=timeout)
            self._anchor_thread.join(timeout)
        undelivered = self._anchor_thread is not None and self._delivered_seq < self._last_seq
        if undelivered:
            # the destination is stuck or failed: the caller still has last_anchor
            logger.error(
                "audit anchor at seq %s was not delivered before close; "
                "read AuditLog.last_anchor to keep it",
                self._last_seq,
            )
        with self._lock:
            errors = []
            if self._unflushed:  # could not be written before shutdown
                self.stats.dropped += self._unflushed
                errors.append("closed with unwritten events")
                self._unflushed = 0
            if undelivered:
                errors.append("last anchor not delivered before close")
            if errors:
                self.stats.last_error = self.stats.last_error or "; ".join(errors)
        if not alive:
            self.backend.close()

    def __enter__(self) -> AuditLog:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- reading -------------------------------------------------------------------------

    def verify(
        self,
        expect_head: str | None = None,
        *,
        keys: Mapping[str, bytes] | Sequence[bytes] | None = None,
        unkeyed_prefix: int | None = None,
        require_mac: bool = False,
        anchors: Iterable[Mapping[str, Any]] | None = None,
    ) -> VerifyReport:
        """Verify the stored chain; the arguments are those of ``verify_records``."""
        return verify_records(
            self.backend.entries(),
            expect_head=expect_head,
            keys=keys,
            unkeyed_prefix=unkeyed_prefix,
            require_mac=require_mac,
            anchors=anchors,
        )

    def records(self) -> Iterator[dict[str, Any]]:
        """Yield the stored records, skipping lines that failed to parse."""
        for _, rec in self.backend.entries():
            if isinstance(rec, dict):
                yield rec


def verify(
    spec: str | os.PathLike[str],
    expect_head: str | None = None,
    *,
    keys: Mapping[str, bytes] | Sequence[bytes] | None = None,
    unkeyed_prefix: int | None = None,
    require_mac: bool = False,
    anchors: Iterable[Mapping[str, Any]] | None = None,
) -> VerifyReport:
    """Verify the chain stored at ``spec`` (anything ``open_backend`` takes).

    The keyword arguments are those of ``verify_records``.
    """
    backend = open_backend(spec)
    try:
        return verify_records(
            backend.entries(),
            expect_head=expect_head,
            keys=keys,
            unkeyed_prefix=unkeyed_prefix,
            require_mac=require_mac,
            anchors=anchors,
        )
    finally:
        backend.close()


def anchor(
    spec: str | os.PathLike[str],
    *,
    key: bytes | None = None,
    key_id: str | None = None,
    keys: Mapping[str, bytes] | Sequence[bytes] | None = None,
    unkeyed_prefix: int | None = None,
) -> dict[str, Any]:
    """Return a checkpoint of the chain stored at ``spec``, after verifying it.

    Args:
        spec: Where the log is stored.
        key: Key that signs the anchor; also used to verify the chain if ``keys`` is not
            given.
        key_id: Id of ``key``; defaults to a digest of the key.
        keys: Keys to verify the chain with (for a rotated log), as in ``verify_records``.
        unkeyed_prefix: As in ``verify_records``.

    Raises:
        ValueError: The chain is empty or does not verify.
    """
    if keys is None and key is not None:
        keys = {check_key(key, key_id): key}
    backend = open_backend(spec)
    try:
        report = verify_records(backend.entries(), keys=keys, unkeyed_prefix=unkeyed_prefix)
    finally:
        backend.close()
    if not report.ok:
        raise ValueError(f"cannot anchor a broken chain: {report.reason}")
    if not report.records:
        raise ValueError("cannot anchor an empty log")
    return make_anchor(
        report.log_id, report.records - 1, report.head, utc_now_iso(), key=key, kid=key_id
    )


def _last_record(backend: Backend) -> dict[str, Any] | None:
    last = getattr(backend, "last_record", None)
    if callable(last):
        rec = last()
        return rec if isinstance(rec, dict) else None
    return None


def _first_log_id(backend: Backend) -> str | None:
    """Return the ``log_id`` of the ``audit.open`` record at seq 0, if there is one."""
    entries = backend.entries()
    try:
        first = next(entries, None)
    finally:
        close = getattr(entries, "close", None)
        if callable(close):
            close()
    rec = first[1] if first is not None else None
    if isinstance(rec, dict) and rec.get("type") == "audit.open":
        data = rec.get("data")
        log_id = data.get("log_id") if isinstance(data, dict) else None
        if isinstance(log_id, str):
            return log_id
    return None


def read(spec: str | os.PathLike[str]) -> Iterator[dict[str, Any]]:
    """Yield the records stored at ``spec``, skipping lines that failed to parse."""
    backend = open_backend(spec)
    try:
        for _, rec in backend.entries():
            if isinstance(rec, dict):
                yield rec
    finally:
        backend.close()
