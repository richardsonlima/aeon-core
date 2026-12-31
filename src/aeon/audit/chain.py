"""Hash chain: how records are sealed and how a chain is verified.

A record is ``{"seq", "ts", "type", "data", "prev", "hash"}``. ``hash`` is the sha256 of
the canonical JSON of every other field, and ``prev`` is the previous record's hash
(``GENESIS`` for the first). Changing, removing or reordering any record breaks the
chain at that point. Removing records from the end does not, unless the expected head
hash is checked (see ``verify_records(expect_head=...)``) or an anchor covers it.

Version 2 records add three fields that stay outside the hash, so the hash formula and
the chain are the same as in version 1: ``v`` (2), and, when the log has a key, ``kid``
(the key id) and ``mac`` (an HMAC-SHA256 of the record's hash). The hash covers ``prev``,
so the MAC of one record also covers everything before it: rebuilding the chain needs
the key. An anchor is a checkpoint ``(log_id, seq, head)`` kept outside the log; it
detects truncation and a rebuilt chain without the key.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from aeon._util import canonical_json, sha256_hex, text_of

GENESIS = "0" * 64
FIELDS = ("seq", "ts", "type", "data", "prev")
VERSION = 2
_KNOWN = frozenset((*FIELDS, "hash", "v", "kid", "mac"))
_MAC_LABEL = b"aeon-audit-v2\n"
_ANCHOR_LABEL = b"aeon-audit-anchor-v1\n"
_KID_LABEL = b"aeon-audit-kid\n"
_KID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MAC_RE = re.compile(r"[0-9a-f]{64}")
MIN_KEY_BYTES = 16
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def key_id(key: bytes) -> str:
    """Return the default id of ``key``: 16 hex chars of a labelled sha256 of the key."""
    return hashlib.sha256(_KID_LABEL + key).hexdigest()[:16]


def check_key(key: bytes, kid: str | None = None) -> str:
    """Validate ``key`` and ``kid`` and return the key id to use.

    Raises:
        ValueError: The key is shorter than 16 bytes, or ``kid`` has characters outside
            ``[A-Za-z0-9._-]``.
    """
    if len(key) < MIN_KEY_BYTES:
        raise ValueError(f"audit key must be at least {MIN_KEY_BYTES} bytes")
    kid = key_id(key) if kid is None else kid
    if not _KID_RE.fullmatch(kid):
        raise ValueError("audit key id must match [A-Za-z0-9._-]{1,64}")
    return kid


def record_mac(key: bytes, kid: str, record_hash_hex: str) -> str:
    """Return the hex HMAC-SHA256 that seals a record's hash under ``key``."""
    msg = _MAC_LABEL + kid.encode() + b"\n" + record_hash_hex.encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def anchor_mac(key: bytes, kid: str, log_id: str | None, seq: int, head: str) -> str:
    """Return the hex HMAC-SHA256 of an anchor (its own label, distinct from records)."""
    msg = _ANCHOR_LABEL + "\n".join([kid, log_id or "", str(seq), head]).encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def make_anchor(
    log_id: str | None,
    seq: int,
    head: str,
    ts: str,
    *,
    key: bytes | None = None,
    kid: str | None = None,
) -> dict[str, Any]:
    """Build an anchor ``{log_id, seq, head, ts[, kid, mac]}`` for the record at ``seq``."""
    anchor: dict[str, Any] = {"log_id": log_id, "seq": seq, "head": head, "ts": ts}
    if key is not None:
        kid = check_key(key, kid)
        anchor["kid"] = kid
        anchor["mac"] = anchor_mac(key, kid, log_id, seq, head)
    return anchor


def keyring(keys: Mapping[str, bytes] | Sequence[bytes] | None) -> dict[str, bytes] | None:
    """Normalise keys given as ``{kid: key}`` or as a list of keys (default ids)."""
    if keys is None:
        return None
    if isinstance(keys, Mapping):
        return {check_key(k, kid): k for kid, k in keys.items()}
    return {check_key(k): k for k in keys}


def record_hash(record: dict[str, Any]) -> str:
    """Return the sha256 hex digest of the canonical JSON of ``record``'s hashed fields."""
    return sha256_hex(canonical_json({k: record.get(k) for k in FIELDS}))


def seal(
    seq: int,
    ts: str,
    kind: str,
    data: Any,
    prev: str,
    *,
    version: int | None = None,
    key: bytes | None = None,
    kid: str | None = None,
) -> dict[str, Any]:
    """Build a record of type ``kind`` linked to ``prev`` and stamp its hash.

    Args:
        seq: Position in the chain, from 0.
        ts: Timestamp string.
        kind: Record type.
        data: JSON-serialisable payload.
        prev: Hash of the previous record, or ``GENESIS``.
        version: Set ``v`` on the record (2 for the current format). ``None`` keeps
            the version 1 shape.
        key: If given, add ``kid`` and ``mac``; implies version 2.
        kid: Key id; defaults to ``key_id(key)``.
    """
    record: dict[str, Any] = {"seq": seq, "ts": ts, "type": kind, "data": data, "prev": prev}
    record["hash"] = record_hash(record)
    if key is not None:
        kid = check_key(key, kid)
        record["v"] = VERSION
        record["kid"] = kid
        record["mac"] = record_mac(key, kid, record["hash"])
    elif version is not None:
        record["v"] = version
    return record


@dataclass
class VerifyReport:
    """Result of verifying a chain. ``first_bad_*`` point at the first broken link."""

    ok: bool
    records: int = 0
    head: str = GENESIS
    first_bad_seq: int | None = None
    first_bad_line: int | None = None
    reason: str | None = None
    warnings: list[str] = field(default_factory=list)
    ts_regressions: int = 0
    macs_checked: int = 0
    macs_unchecked: int = 0
    anchors_checked: int = 0
    log_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the report as a plain dict."""
        return asdict(self)


class ParseFailure:
    """Placeholder yielded by a backend for a line it cannot decode."""

    def __init__(self, error: str) -> None:
        self.error = error


Entry = tuple[int, "dict[str, Any] | ParseFailure"]


MAX_DEPTH = 200
"""Deepest nesting of a stored payload. A JSON reader stops at its own recursion limit, which
changes with the Python version and with the depth of the caller."""


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build an object; refuse a repeated key, of which a reader would see only one value."""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("a key appears twice in the same object")
    return obj


def _float(text: str) -> float:
    """Read a number; refuse digits the log does not write, which the hash would not cover."""
    value = float(text)
    if repr(value) != text:
        raise ValueError("a number is not written as the log writes it")
    return value


_ENCODER = json.JSONEncoder(ensure_ascii=False, default=str)
_DECODER = json.JSONDecoder(object_pairs_hook=_unique, parse_float=_float)


def storable(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``data`` as a reader will get it back from the log.

    The hash is taken over this form. It would not match otherwise: JSON turns the key ``1``
    into ``"1"``, which sorts differently, and a value changed by its owner after the
    hash would be stored changed. A lone surrogate, which has no UTF-8 form, is kept as the
    text of its escape.

    Raises:
        ValueError: The payload is nested deeper than ``MAX_DEPTH``, or two keys become one.
        Exception: Whatever serialising a value of the caller raises.
    """
    text = _ENCODER.encode(data)
    try:
        text.encode()
    except UnicodeEncodeError:
        text = _SURROGATE_RE.sub(lambda m: f"\\\\u{ord(m[0]):04x}", text)
    obj: dict[str, Any] = _DECODER.decode(text)
    if text.count("[") + text.count("{") > MAX_DEPTH and _deeper_than(obj, MAX_DEPTH):
        raise ValueError(f"nested deeper than {MAX_DEPTH} levels")
    return obj


def storable_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``data`` with only the fields that cannot be stored replaced by their text.

    A decision whose arguments have no JSON form keeps its tool, verdict and the rest.
    """
    fields: dict[str, Any] = {}
    try:
        return storable(data)
    except Exception:  # also what the values of the caller raise
        for key, value in data.items():
            try:
                part = storable({key: value})
            except Exception:
                mark = {"unserialisable": True, "repr": text_of(value)}
                part = storable({text_of(key, 200): mark})
            for name, stored in part.items():
                while name in fields or name == "unserialisable":  # never replace a field
                    name += "_"
                fields[name] = stored
    return {**fields, "unserialisable": True}


def _deeper_than(obj: Any, limit: int) -> bool:
    """Whether a decoded JSON value nests more than ``limit`` containers."""
    level = [obj]
    for _ in range(limit):
        level = [
            part
            for box in level
            for part in (box.values() if isinstance(box, dict) else box)
            if isinstance(part, dict | list)
        ]
        if not level:
            return False
    return True


def decode_record(text: object) -> dict[str, Any] | ParseFailure:
    """Decode one stored record, or say why it cannot be decoded."""
    if not isinstance(text, str):  # a database column can hold another type
        return ParseFailure(f"record is stored as {type(text).__name__}, not as text")
    try:
        obj = _DECODER.decode(text)
    except json.JSONDecodeError as exc:
        return ParseFailure(f"invalid JSON: {exc.msg} at column {exc.colno}")
    except (ValueError, RecursionError) as exc:  # a number too long, or nesting too deep
        return ParseFailure(f"invalid JSON: {exc}")  # or a key that hides another
    return obj if isinstance(obj, dict) else ParseFailure("record is not a JSON object")


def parse_jsonl(lines: Iterable[str]) -> Iterator[Entry]:
    """Yield ``(line number, record)`` per non-blank line, or a ``ParseFailure`` for bad lines."""
    for lineno, line in enumerate(lines, start=1):
        if line.strip():
            yield lineno, decode_record(line)


def damaged_record(line: int, failure: ParseFailure) -> dict[str, Any]:
    """Stand in for a line that cannot be decoded, so that a reader sees it is there.

    It has no hash: an export that contains one does not verify.
    """
    return {"type": "audit.damaged", "line": line, "error": failure.error}


def is_damaged(record: Mapping[str, Any]) -> bool:
    """Whether ``record`` comes from ``damaged_record`` and not from the log."""
    return record.get("type") == "audit.damaged" and "hash" not in record


def _link_failure(rec: dict[str, Any], prev: str, expected_seq: int) -> tuple[Any, str] | None:
    """Return ``(seq, reason)`` if ``rec`` does not extend the chain, else ``None``."""
    missing = [k for k in (*FIELDS, "hash") if k not in rec]
    if missing:
        return rec.get("seq"), f"missing fields: {', '.join(missing)}"
    seq = rec["seq"]
    if len(rec) > len(FIELDS) + 1 and (extra := sorted(rec.keys() - _KNOWN)):
        return seq, f"fields the hash does not cover: {', '.join(map(ascii, extra))}"
    if seq != expected_seq:
        return seq, f"sequence gap: expected {expected_seq}, found {seq}"
    if rec["prev"] != prev:
        return seq, "prev does not match the previous record's hash"
    try:
        same = record_hash(rec) == rec["hash"]
    except (ValueError, RecursionError) as exc:  # the log never writes such a record
        return seq, f"record content cannot be hashed: {exc}"
    if not same:
        return seq, "hash mismatch: record content was changed"
    return None


@dataclass
class _KeyState:
    """Key-ring progress while walking a chain: which key is active, where the MACs are."""

    ring: dict[str, bytes]
    unkeyed_prefix: int | None
    active: str | None = None
    keyed_at_prefix: bool = False


def _mac_failure(rec: dict[str, Any], ks: _KeyState) -> str | None:
    """Check ``rec``'s MAC against the key ring; return a reason on failure."""
    seq = rec["seq"]
    if "mac" not in rec:
        if ks.unkeyed_prefix is not None and seq < ks.unkeyed_prefix:
            return None
        return "missing MAC: record is not sealed with the audit key"
    kid, mac = rec.get("kid"), rec["mac"]
    key = ks.ring.get(kid) if isinstance(kid, str) else None
    if key is None or not isinstance(kid, str):
        return f"unknown key id {kid!r}"
    if ks.active is not None and kid != ks.active:
        return f"record sealed with key {kid!r}, but key {ks.active!r} is active"
    if not _mac_equal(record_mac(key, kid, rec["hash"]), mac):
        return "MAC mismatch: record was rewritten without the audit key"
    ks.active = kid
    if ks.unkeyed_prefix is not None and seq == ks.unkeyed_prefix:
        ks.keyed_at_prefix = True
    if rec.get("type") == "audit.key_rotated":
        raw = rec.get("data")
        data: dict[str, Any] = raw if isinstance(raw, dict) else {}
        if data.get("from_kid") != kid or not isinstance(data.get("to_kid"), str):
            return "key rotation record does not name the active key"
        ks.active = data["to_kid"]
    return None


def _mac_equal(expected: str, got: object) -> bool:
    """Compare a computed MAC with one read from a file, in constant time."""
    if not isinstance(got, str):
        return False
    return hmac.compare_digest(expected.encode("ascii"), got.encode("utf-8", "replace"))


def _seal_shape_failure(rec: dict[str, Any]) -> str | None:
    """Refuse a ``kid`` or ``mac`` that no log writes: the hash does not cover them."""
    if "kid" not in rec and "mac" not in rec:
        return None
    kid, mac = rec.get("kid"), rec.get("mac")
    if not isinstance(kid, str) or not _KID_RE.fullmatch(kid):
        return "malformed or missing key id"
    if not isinstance(mac, str) or not _MAC_RE.fullmatch(mac):
        return "malformed or missing MAC"
    return None


def _version_failure(rec: dict[str, Any], seen_v2: bool) -> str | None:
    v = rec.get("v", 1)
    if v not in (1, VERSION) or isinstance(v, bool):
        return f"unknown record version {v!r}"
    if v == 1 and seen_v2:
        return "version regression: a version 1 record follows a version 2 record"
    return None


def verify_records(
    entries: Iterable[Entry],
    *,
    expect_head: str | None = None,
    keys: Mapping[str, bytes] | Sequence[bytes] | None = None,
    unkeyed_prefix: int | None = None,
    require_mac: bool = False,
    anchors: Iterable[Mapping[str, Any]] | None = None,
) -> VerifyReport:
    """Recompute the chain and stop at the first broken link.

    Args:
        entries: ``(line number, record)`` pairs, as yielded by a backend.
        expect_head: Fail unless the chain ends at this hash.
        keys: Audit keys, as ``{kid: key}`` or a list of keys. When given, every record
            from ``unkeyed_prefix`` on must carry a valid MAC from the active key; after an
            ``audit.key_rotated`` record only the new key is accepted.
        unkeyed_prefix: Records with ``seq`` below this have no MAC (the key was turned on
            at this ``seq``). The record at this ``seq`` must carry a valid MAC.
        require_mac: Fail when MACs cannot be checked because no key was given.
        anchors: Checkpoints ``{log_id, seq, head[, kid, mac]}`` kept outside the log.
            Each one for this log must match the chain; one past its end means the log was
            truncated. Anchors for other logs are skipped; if none is for this log, the
            check fails.
    """
    walk = _Walk(keyring(keys), unkeyed_prefix, anchors)
    report = walk.report
    for lineno, rec in entries:
        failure = walk.step(rec)
        if failure is not None:
            seq, reason = failure
            return walk.fail(lineno, seq, reason)
    failure = walk.finish(require_mac)
    if failure is not None:
        return walk.fail(None, *failure)
    if expect_head is not None and expect_head != report.head:
        report.ok = False
        report.reason = (
            f"head mismatch: expected {expect_head}, chain ends at {report.head} "
            "(records were removed from the end, or the chain was rebuilt)"
        )
    return report


class _Walk:
    """State of one pass over a chain: links, versions, MACs and anchored hashes."""

    def __init__(
        self,
        ring: dict[str, bytes] | None,
        unkeyed_prefix: int | None,
        anchors: Iterable[Mapping[str, Any]] | None,
    ) -> None:
        self.report = VerifyReport(ok=True)
        self.ring = ring
        self.unkeyed_prefix = unkeyed_prefix
        self.ks = _KeyState(ring, unkeyed_prefix) if ring is not None else None
        self.anchors = list(anchors) if anchors is not None else None
        self.anchor_seqs = {
            a.get("seq") for a in self.anchors or () if isinstance(a.get("seq"), int)
        }
        self.hashes: dict[int, str] = {}
        self.prev = GENESIS
        self.seq = 0
        self.last_ts: str | None = None
        self.seen_v2 = False

    def fail(self, lineno: int | None, seq: int | None, reason: str) -> VerifyReport:
        r = self.report
        r.ok, r.first_bad_line, r.first_bad_seq, r.reason = False, lineno, seq, reason
        return r

    def _seal_failure(self, rec: dict[str, Any]) -> str | None:
        """Check what the hash does not cover: the version, the key id and the MAC."""
        bad = _version_failure(rec, self.seen_v2)
        if bad is None and self.ks is not None:
            bad = _mac_failure(rec, self.ks)
            self.report.macs_checked += "mac" in rec and bad is None
        return bad or _seal_shape_failure(rec)

    def step(self, rec: dict[str, Any] | ParseFailure) -> tuple[Any, str] | None:
        """Check one record; return ``(seq, reason)`` if it breaks the chain."""
        if isinstance(rec, ParseFailure):
            return self.seq, rec.error
        broken = _link_failure(rec, self.prev, self.seq)
        if broken is not None:
            return broken
        bad = self._seal_failure(rec)
        if bad is not None:
            return rec["seq"], bad
        if self.ks is None and "mac" in rec:
            self.report.macs_unchecked += 1
        self.seen_v2 = self.seen_v2 or rec.get("v") == VERSION
        if self.seq == 0 and rec.get("type") == "audit.open":
            data = rec.get("data")
            if isinstance(data, dict) and isinstance(data.get("log_id"), str):
                self.report.log_id = data["log_id"]
        if self.seq in self.anchor_seqs:
            self.hashes[self.seq] = rec["hash"]
        ts = rec["ts"]
        if self.last_ts is not None and isinstance(ts, str) and ts < self.last_ts:
            self.report.ts_regressions += 1
        self.last_ts = ts if isinstance(ts, str) else self.last_ts
        self.prev = rec["hash"]
        self.seq += 1
        self.report.records += 1
        return None

    def finish(self, require_mac: bool) -> tuple[int | None, str] | None:
        """Close the pass: prefix, unchecked MACs and anchors."""
        r = self.report
        r.head = self.prev
        if r.ts_regressions:
            r.warnings.append(
                f"{r.ts_regressions} timestamp(s) go backwards (clock skew?); "
                "order is defined by seq, not ts"
            )
        prefix = self.unkeyed_prefix
        if self.ks is not None and prefix is not None and not self.ks.keyed_at_prefix:
            return prefix, (
                f"no record sealed with the audit key at seq {prefix} "
                "(the log ends inside its unkeyed prefix: truncated?)"
            )
        if r.macs_unchecked:
            msg = f"{r.macs_unchecked} MAC(s) not checked: pass the audit key to check them"
            if require_mac:
                return None, msg
            r.warnings.append(msg)
        elif require_mac and self.ks is None and r.records:
            return None, "no MAC to check: the log is not sealed with a key"
        if self.anchors is not None:
            return _anchor_failure(self.anchors, r, self.hashes, self.ring)
        return None


def _anchor_failure(
    anchors: list[Mapping[str, Any]],
    report: VerifyReport,
    hashes: dict[int, str],
    ring: dict[str, bytes] | None,
) -> tuple[int | None, str] | None:
    """Check anchors against the walked chain; return ``(seq, reason)`` on failure."""
    mine = [a for a in anchors if a.get("log_id") == report.log_id]
    skipped = len(anchors) - len(mine)
    if not mine:
        return None, (
            f"none of the {len(anchors)} anchor(s) is for this log (log_id {report.log_id!r})"
        )
    if skipped:
        report.warnings.append(f"{skipped} anchor(s) for other logs skipped")
    for a in mine:
        seq, head = a.get("seq"), a.get("head")
        if not isinstance(seq, int) or isinstance(seq, bool) or not isinstance(head, str):
            return None, "malformed anchor: needs an integer seq and a head hash"
        if "mac" in a:
            kid = a.get("kid")
            key = ring.get(kid) if ring is not None and isinstance(kid, str) else None
            if key is None or not isinstance(kid, str):
                report.warnings.append(f"anchor at seq {seq}: MAC not checked (key {kid!r})")
            elif not _mac_equal(anchor_mac(key, kid, report.log_id, seq, head), a["mac"]):
                return seq, f"anchor at seq {seq} has an invalid MAC (forged anchor)"
        if seq >= report.records:
            return seq, (
                f"truncated: an anchor covers seq {seq}, but the chain ends at seq "
                f"{report.records - 1}"
            )
        if hashes.get(seq) != head:
            return seq, f"anchor mismatch at seq {seq}: the chain was rewritten"
        report.anchors_checked += 1
    return None
