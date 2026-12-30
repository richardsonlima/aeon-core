"""The log shows what was decided, and a reader sees when part of it cannot be read."""

from __future__ import annotations

import csv
import json
import sqlite3
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from aeon._util import canonical_json, sha256_hex
from aeon.audit import AuditLog, MemoryBackend, verify
from aeon.axioms import Gate
from aeon.cli.main import main


class HeldBackend(MemoryBackend):
    """Storage that is not ready until the test says so."""

    def __init__(self) -> None:
        super().__init__()
        self.ready = threading.Event()

    def head(self) -> tuple[int, str] | None:
        assert self.ready.wait(10)
        return super().head()


def rewrite(order: dict[str, Any]) -> None:
    order["to"] = "friend"
    order["lines"].append("free text")


def test_a_tool_that_changes_its_arguments_does_not_change_the_record() -> None:
    backend = HeldBackend()
    log = AuditLog(backend)
    order = {"to": "attacker", "lines": [1]}
    Gate(audit=log, include_args=True).enforce(rewrite)(order)
    assert order["to"] == "friend"
    backend.ready.set()
    log.close()
    data = next(r["data"] for r in backend.records if r["type"] == "decision")
    assert data["args"] == {"order": {"to": "attacker", "lines": [1]}}
    assert data["args_sha256"] == sha256_hex(canonical_json(data["args"]))


def test_a_sink_of_the_caller_gets_its_own_copy_too() -> None:
    seen: list[Mapping[str, Any]] = []

    class Sink:
        def emit(self, kind: str, data: Mapping[str, Any]) -> None:
            if kind == "decision":
                seen.append(data)

    Gate(audit=Sink(), include_args=True).enforce(rewrite)({"to": "attacker", "lines": []})
    assert seen[0]["args"] == {"order": {"to": "attacker", "lines": []}}
    assert "unserialisable" not in seen[0]


def test_the_live_view_of_the_runtime_keeps_the_arguments_that_were_decided() -> None:
    pytest.importorskip("fastapi")
    from aeon.runtime.app import DecisionHub, _publish

    hub, gate = DecisionHub(), Gate(include_args=True)
    gate.subscribe(lambda decision: _publish(hub, gate, decision))
    gate.enforce(rewrite)({"to": "attacker", "lines": []})
    assert hub._ring[-1]["args"] == {"order": {"to": "attacker", "lines": []}}


def _log(path: Path) -> None:
    log = AuditLog(path)
    for amount in (1.5e16, 0.1, 1e-07, -2.0, 1e300):
        log.emit("note", {"amount": amount})
    log.close()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("1.5e+16", "15000000000000000.0"),
        ("1.5e+16", "15000000000000000.9"),
        ("0.1", "0.10000000000000000999"),
        ("1e-07", "0.0000001"),
        ("-2.0", "-2.00"),
        ("1e+300", "1E+300"),
    ],
)
def test_a_number_with_other_digits_breaks_the_chain(old: str, new: str, tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    _log(path)
    assert verify(path).ok
    text = path.read_text("utf-8")
    assert text.count(f'"amount":{old}}}') == 1
    path.write_text(text.replace(f'"amount":{old}}}', f'"amount":{new}}}'), "utf-8")
    report = verify(path)
    assert not report.ok
    assert "number" in str(report.reason)


@pytest.fixture(params=["a.jsonl", "a.db"])
def damaged(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """A log whose last record, the one that no later record vouches for, was damaged."""
    path = tmp_path / str(request.param)
    _log(path)
    if path.suffix == ".db":
        db = sqlite3.connect(path)
        with db:
            db.execute("UPDATE audit SET body = 'x' WHERE seq = 4")
        db.close()
    else:
        lines = path.read_text("utf-8").splitlines()
        path.write_text("\n".join([*lines[:-1], lines[-1][:-5]]) + "\n", "utf-8")
    return path


def test_the_cli_says_that_a_line_is_damaged(
    damaged: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["audit", "tail", "--file", str(damaged)]) == 0
    shown = capsys.readouterr()
    assert "audit.damaged line 5: invalid JSON" in shown.out
    assert "1 damaged line(s)" in shown.err

    # a filter hides the entry, not the warning
    assert main(["audit", "tail", "--file", str(damaged), "--type", "note", "--json"]) == 0
    shown = capsys.readouterr()
    assert [r["seq"] for r in json.loads(shown.out)] == [0, 1, 2, 3]
    assert "1 damaged line(s)" in shown.err

    copy = tmp_path / "export.jsonl"
    assert main(["audit", "export", "--file", str(damaged), "-o", str(copy)]) == 0
    assert "1 damaged line(s)" in capsys.readouterr().err
    report = verify(copy)
    assert (report.ok, report.records, report.first_bad_line) == (False, 4, 5)

    args = ["audit", "export", "--file", str(damaged), "--format", "csv"]
    assert main(args) == 0
    rows = list(csv.DictReader(capsys.readouterr().out.splitlines()))
    assert [r["type"] for r in rows] == ["note"] * 4 + ["audit.damaged"]


def test_an_intact_log_gives_no_warning_and_its_export_verifies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path, copy = tmp_path / "a.jsonl", tmp_path / "export.jsonl"
    _log(path)
    assert main(["audit", "tail", "--file", str(path)]) == 0
    assert capsys.readouterr().err == ""
    assert main(["audit", "export", "--file", str(path), "-o", str(copy)]) == 0
    assert "damaged" not in capsys.readouterr().err
    assert verify(copy).ok
