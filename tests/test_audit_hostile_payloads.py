"""Arguments chosen by a model must not remove records from the log, stop it or fake damage."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import tracemalloc
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from aeon._util import describe, digest
from aeon.audit import AuditLog, read, verify
from aeon.audit.chain import GENESIS, MAX_DEPTH, decode_record, seal, storable, storable_fields
from aeon.axioms import Action, Gate
from aeon.axioms.builtin import deny_tools
from aeon.cli.main import main


def nest(depth: int) -> list[Any]:
    value: list[Any] = []
    for _ in range(depth):
        value = [value]
    return value


class NoText:
    def __repr__(self) -> str:
        raise RuntimeError("no text")


class NoStr:
    def __str__(self) -> str:
        raise KeyError("no str")


def cycle() -> list[Any]:
    loop: list[Any] = []
    loop.append(loop)
    return loop


HOSTILE = {
    "long integer": 10**5000,
    "nested past the reader": nest(5000),
    "value without repr": NoText(),
    "value without str": NoStr(),
    "lone surrogate": "\ud800",
    "surrogate key": {"\ud800": 1},
    "integer keys": {1: 0, 10: 0, 2: 0},
    "mixed keys": {1: 0, "a": 0},
    "cycle": cycle(),
}


@pytest.fixture(params=["audit.jsonl", "audit.db"])
def spec(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return tmp_path / str(request.param)


@pytest.fixture
def make_gate(spec: Path) -> Iterator[Any]:
    logs: list[AuditLog] = []

    def make(**options: Any) -> Gate:
        logs.append(AuditLog(spec))
        rules = [deny_tools(["rm"])]
        return Gate(rules, audit=logs[-1], mode="enforce", **options)

    yield make
    for log in logs:
        log.close(0.5)


@pytest.mark.parametrize("include_args", [False, True])
@pytest.mark.parametrize("name", HOSTILE)
def test_the_decision_is_recorded(
    name: str, include_args: bool, make_gate: Any, spec: Path
) -> None:
    gate = make_gate(include_args=include_args)
    blocked = gate.decide(Action("rm", {"x": HOSTILE[name]}, agent="one"))
    gate.decide(Action("ls", {}, agent="two"))
    assert gate.audit.flush(5)
    assert not blocked.allowed
    assert gate.counters["gate_errors"] == 0
    report = verify(spec)
    assert (report.ok, report.reason) == (True, None)
    first, *_, last = [r["data"] for r in read(spec) if r["type"] == "decision"]
    assert last["tool"] == "ls"
    assert (first["tool"], first["verdict"], first["allowed"]) == ("rm", "BLOCK", False)
    assert first["decision_id"] == blocked.id
    if not include_args:
        assert "unserialisable" not in first


def test_only_the_offending_field_becomes_text(make_gate: Any, spec: Path) -> None:
    gate = make_gate(include_args=True)
    long_key = "k" * 3000  # it used to push the verdict out of the text that was kept
    gate.decide(Action("rm", {long_key: nest(250)}, agent="one"))
    gate.audit.flush(5)
    [data] = [r["data"] for r in read(spec) if r["type"] == "decision"]
    assert data["unserialisable"] is True
    assert data["args"]["unserialisable"] is True
    assert data["args"]["repr"].startswith("{'kkk")
    assert data["arg_keys"] == [long_key]
    assert data["verdict"] == "BLOCK"


def test_a_surrogate_in_a_name_is_kept_as_its_escape(make_gate: Any, spec: Path) -> None:
    gate = make_gate()
    gate.decide(Action("rm\ud800", {"\udfff": 1}, agent='a"\\\ud800'))
    gate.audit.flush(5)
    [data] = [r["data"] for r in read(spec) if r["type"] == "decision"]
    assert data["tool"] == r"rm\ud800"
    assert data["agent"] == r'a"\\ud800'
    assert data["arg_keys"] == [r"\udfff"]
    assert verify(spec).ok


def test_keys_that_become_one_are_not_merged() -> None:
    value = {1: "a", "1": "b"}
    with pytest.raises(ValueError, match="same JSON form"):
        storable({"x": value})
    kept = storable_fields({"x": value, "y": 1})
    assert kept == {
        "x": {"unserialisable": True, "repr": repr(value)},
        "y": 1,
        "unserialisable": True,
    }


def test_no_field_replaces_another() -> None:
    assert storable_fields({1: "a", "1": "b"}) == {"1": "a", "1_": "b", "unserialisable": True}
    kept = storable_fields({"unserialisable": "mine", "x": nest(300)})
    assert kept["unserialisable_"] == "mine"
    assert kept["unserialisable"] is True


def test_argument_names_without_text_are_recorded(make_gate: Any, spec: Path) -> None:
    gate = make_gate()
    gate.decide(Action("rm", {10**5000: 1, NoText(): 2, "a": 3}))  # type: ignore[dict-item]
    gate.audit.flush(5)
    [data] = [r["data"] for r in read(spec) if r["type"] == "decision"]
    assert data["verdict"] == "BLOCK"
    assert len(data["arg_keys"]) == 3


def test_a_sealing_failure_is_an_outage_and_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aeon.audit import log as log_module

    path = tmp_path / "a.jsonl"
    log = AuditLog(path, retry_max_s=0.05)
    real, failed = log_module.seal, threading.Event()

    def broken(*args: Any, **kwargs: Any) -> Any:
        failed.set()
        raise RuntimeError("cannot seal")

    # a backend that can confirm a batch must not be asked about one it never received
    log.backend.holds = lambda *_: pytest.fail("asked")  # type: ignore[attr-defined]
    monkeypatch.setattr(log_module, "seal", broken)
    log.emit("note", {"i": 0})
    assert failed.wait(5)
    assert not log.flush(0.2)
    assert not log.healthy
    monkeypatch.setattr(log_module, "seal", real)
    assert log.flush(5)
    log.close()
    assert [r["data"] for r in read(path) if r["type"] == "note"] == [{"i": 0}]
    assert verify(path).ok


def test_a_long_text_with_many_brackets_is_cheap() -> None:
    text = "f([x])\n" * 300_000
    tracemalloc.start()
    try:
        assert storable({"code": text}) == {"code": text}
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 20 * len(text)


def test_no_depth_of_nesting_stops_the_log(make_gate: Any, spec: Path) -> None:
    # the depth that used to kill the writer depends on the interpreter: try them all
    gate = make_gate(include_args=True)
    limit = sys.getrecursionlimit()
    depths = [*range(1, limit, 25), *range(limit - 100, limit + 20)]
    for depth in depths:
        gate.decide(Action("ls", {"x": nest(depth)}, agent=str(depth)))
    assert gate.audit.flush(20)
    assert verify(spec).ok
    assert sum(r["type"] == "decision" for r in read(spec)) == len(depths)


def test_the_hash_covers_what_is_stored_when_a_value_changes_late(tmp_path: Path) -> None:
    class Changing:
        reads = 0

        def __str__(self) -> str:
            self.reads += 1
            return f"read {self.reads}"

    log = AuditLog(tmp_path / "a.jsonl")
    log.emit("note", {"x": Changing()})
    log.close()
    assert verify(tmp_path / "a.jsonl").ok


def test_storable_limits_nesting_and_ignores_brackets_in_text() -> None:
    assert storable({"x": nest(MAX_DEPTH - 2)})
    with pytest.raises(ValueError, match="nested deeper"):
        storable({"x": nest(MAX_DEPTH - 1)})
    assert storable({"x": '["\\{' * 300, "y": [{}] * 300})


def test_digest_is_stable_and_tells_values_apart() -> None:
    values = [10**5000, 10**5000 + 1, nest(5000), nest(5001), {"a": nest(5000)}, {"b": nest(5000)}]
    assert len({digest({"x": v}) for v in values}) == len(values)
    assert digest(nest(5000)) == digest(nest(5000))
    # the common case keeps the digest it always had
    assert digest({"b": 1, "a": "é"}) == (
        "aa58fba8483623bed37c1b02edfccbdd9a53123837c20bfa4cb4049993a2872e"
    )


def test_describe_marks_cycles_and_not_repeats() -> None:
    shared = [1]
    assert "".join(describe([shared, shared])) == "list(list(1,)list(1,))"
    assert "".join(describe(cycle())) == "list(<cycle>,)"
    assert "".join(describe({"k": NoText()})) == "dict(tuple('k',<NoText>,))"


DAMAGE = {
    "long number": '{"seq": ' + "9" * 5000 + "}",
    "deep nesting": "[" * 200_000,
    "not an object": "[1]",
    "not JSON": "{",
}


@pytest.mark.parametrize("name", DAMAGE)
def test_a_damaged_line_is_reported_not_raised(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "a.jsonl"
    log = AuditLog(path)
    for i in range(3):
        log.emit("note", {"i": i})
    log.close()
    lines = path.read_text("utf-8").splitlines()
    lines[1] = DAMAGE[name]
    path.write_text("\n".join(lines) + "\n", "utf-8")
    report = verify(path)
    assert (report.ok, report.records, report.first_bad_line) == (False, 1, 2)
    assert [r["data"]["i"] for r in read(path)] == [0, 2]
    assert main(["audit", "verify", "--file", str(path)]) == 1
    assert main(["audit", "tail", "--file", str(path)]) == 0
    assert main(["audit", "shadow-report", "--file", str(path)]) == 1
    main(["audit", "chain", "missing", "--file", str(path)])
    assert "unexpected" not in capsys.readouterr().err


def test_a_forged_record_that_cannot_be_hashed_is_a_broken_chain(tmp_path: Path) -> None:
    record = seal(0, "t", "note", {"x": 1}, GENESIS)
    record["data"], record["ts"] = {"x": "\ud800"}, "\udfff"
    path = tmp_path / "a.jsonl"
    path.write_text(json.dumps(record) + "\n", "utf-8")
    report = verify(path)
    assert not report.ok
    assert "cannot be hashed" in str(report.reason)
    done = subprocess.run(
        [sys.executable, "-m", "aeon.cli.main", "audit", "tail", "--file", str(path)],
        capture_output=True,
        env={"PYTHONIOENCODING": "utf-8", "PATH": "", "SYSTEMROOT": "C:\\Windows"},
    )
    assert done.returncode == 0, done.stderr
    assert b"<U+DFFF>" in done.stdout


def test_decode_record_accepts_an_object() -> None:
    assert decode_record('{"seq": 0}') == {"seq": 0}
