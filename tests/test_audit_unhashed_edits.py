"""An edit that leaves the hashed values alone still shows a reader something else."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from aeon.audit import AuditLog, verify

KEY = b"k" * 32


def _add(line: str, name: str, value: str) -> str:
    return f'{line[:-1]},"{name}":{value}}}'


EDITS: dict[str, tuple[Callable[[str], str], str]] = {
    "second data": (lambda s: s.replace('"data":{', '"data":{"tool":"ls"},"data":{', 1), "twice"),
    "second tool": (lambda s: s.replace('"tool":"rm"', '"tool":"ls","tool":"rm"', 1), "twice"),
    "same key, escaped": (
        lambda s: s.replace('"tool":"rm"', '"\\u0074ool":"ls","tool":"rm"', 1),
        "twice",
    ),
    "extra field": (lambda s: s.replace('{"seq"', '{"allowed":true,"seq"', 1), "'allowed'"),
    "text in kid": (lambda s: _add(s, "kid", '{"verdict":"GO"}'), "twice|key id"),
    "text in mac": (lambda s: _add(s, "mac", '"approved by admin"'), "twice|key id"),
    "a bad mac": (
        lambda s: _add(_add(s, "kid", '"k"'), "mac", '"x"'),
        "twice|malformed or missing MAC",
    ),
}


@pytest.mark.parametrize("key", [None, KEY], ids=["plain", "keyed"])
@pytest.mark.parametrize("name", EDITS)
def test_the_edit_breaks_the_chain(name: str, key: bytes | None, tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    log = AuditLog(path, key=key)
    for i in range(3):
        log.emit("note", {"i": i, "tool": "rm"})
    log.close()
    keys = [key] if key else None
    before = verify(path, keys=keys)
    assert before.ok
    edit, reason = EDITS[name]
    lines = path.read_text("utf-8").splitlines()
    edited = edit(lines[1])
    assert edited != lines[1]
    path.write_text("\n".join([lines[0], edited, *lines[2:]]) + "\n", "utf-8")
    report = verify(path, keys=keys)
    assert (report.ok, report.records, report.first_bad_line) == (False, 1, 2)
    assert re.search(reason, str(report.reason))


@pytest.mark.parametrize(
    ("column", "value", "reason"),
    [
        ("body", "CAST(body AS BLOB)", "not as text"),
        ("body", """replace(body, '"tool":', '"tool":"ls","tool":')""", "twice"),
        ("body", """replace(body, '{"seq":', '{"allowed":true,"seq":')""", "'allowed'"),
        ("hash", "'x'", "does not match its record"),
        ("seq", "100", "does not match its record"),
    ],
)
def test_the_edit_of_a_sqlite_row_breaks_the_chain(
    column: str, value: str, reason: str, tmp_path: Path
) -> None:
    path = tmp_path / "a.db"
    log = AuditLog(path)
    for i in range(3):
        log.emit("note", {"i": i, "tool": "rm"})
    log.close()
    assert verify(path).ok
    db = sqlite3.connect(path)
    with db:
        # the body is compact or spaced JSON depending on the writer: compact it first
        for seq, body in db.execute("SELECT seq, body FROM audit").fetchall():
            compact = json.dumps(json.loads(body), separators=(",", ":"))
            db.execute("UPDATE audit SET body = ? WHERE seq = ?", (compact, seq))
    assert verify(path).ok
    with db:
        db.execute(f"UPDATE audit SET {column} = {value} WHERE seq = 2")
    db.close()
    report = verify(path)
    assert (report.ok, report.records) == (False, 2)
    assert reason in str(report.reason)


def test_a_kid_without_its_mac_is_refused_in_the_unkeyed_part(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    log = AuditLog(path)
    log.emit("note", {"i": 0})
    log.close()
    log = AuditLog(path, key=KEY)
    log.emit("note", {"i": 1})
    log.close()
    assert verify(path, keys=[KEY], unkeyed_prefix=1).ok
    first, *rest = path.read_text("utf-8").splitlines()
    path.write_text("\n".join([_add(first, "kid", '"approved"'), *rest]) + "\n", "utf-8")
    report = verify(path, keys=[KEY], unkeyed_prefix=1)
    assert (report.ok, report.first_bad_line) == (False, 1)
