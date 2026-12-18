"""Keyed audit log: MAC per record, key rotation, unkeyed prefix, anchors.

Each attack is written as a test: rewrite the chain without the key, strip the MACs,
downgrade to version 1, use a retired key, truncate to the unkeyed prefix, reopen
without the key, lose an anchor to a backend failure, forge or misdirect an anchor.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from aeon._util import canonical_json
from aeon.audit import (
    GENESIS,
    AuditLog,
    MemoryBackend,
    SqliteBackend,
    anchor,
    key_id,
    load_key,
    make_anchor,
    read,
    seal,
    verify,
    verify_records,
    write_key,
)
from aeon.cli.main import main

K1 = bytes(range(32))
K2 = bytes(range(32, 64))
K_EVIL = b"\xee" * 32


def emit_n(log: AuditLog, n: int, start: int = 0) -> None:
    for i in range(start, start + n):
        log.emit("decision", {"i": i})
    assert log.flush(5)


def entries(records: list[dict[str, Any]]) -> list[tuple[int, Any]]:
    return list(enumerate(records, start=1))


def keyed_records(n: int = 6, key: bytes = K1) -> list[dict[str, Any]]:
    be = MemoryBackend()
    with AuditLog(be, key=key) as log:
        emit_n(log, n)
    return [dict(r) for r in be.records]


def reseal_all(records: list[dict[str, Any]], key: bytes | None) -> list[dict[str, Any]]:
    """Rebuild a whole chain from the records' content, with another key or none."""
    out: list[dict[str, Any]] = []
    prev = GENESIS
    for r in records:
        new = seal(r["seq"], r["ts"], r["type"], r["data"], prev, version=2, key=key)
        out.append(new)
        prev = new["hash"]
    return out


# -- envelope ------------------------------------------------------------------------------


def test_keyed_records_carry_version_kid_and_mac_outside_the_hash() -> None:
    recs = keyed_records(3)
    assert recs[0]["type"] == "audit.open" and len(recs[0]["data"]["log_id"]) == 32
    for r in recs:
        assert r["v"] == 2 and r["kid"] == key_id(K1) and len(r["mac"]) == 64
    r = verify_records(entries(recs), keys=[K1])
    assert r.ok and r.records == 4 and r.macs_checked == 4
    assert r.log_id == recs[0]["data"]["log_id"]


def frozen_v071_hash(record: dict[str, Any]) -> str:
    # copy of the 0.7.1 record_hash: a keyed log must still verify with it
    fields = ("seq", "ts", "type", "data", "prev")
    return hashlib.sha256(canonical_json({k: record.get(k) for k in fields}).encode()).hexdigest()


def test_keyed_log_verifies_with_the_old_hash_formula() -> None:
    prev = GENESIS
    for r in keyed_records(5):
        assert r["prev"] == prev and frozen_v071_hash(r) == r["hash"]
        prev = r["hash"]


def test_unkeyed_log_keeps_the_version_1_shape() -> None:
    be = MemoryBackend()
    with AuditLog(be) as log:
        emit_n(log, 3)
    assert [r["type"] for r in be.records] == ["decision"] * 3
    assert all("v" not in r and "mac" not in r for r in be.records)


def test_log_writes_its_own_records_only() -> None:
    with AuditLog(MemoryBackend()) as log:
        for kind in ("audit.open", "audit.key_rotated", "audit.key_missing"):
            with pytest.raises(ValueError, match="written by the audit log"):
                log.emit(kind, {})


def test_key_and_key_id_are_validated() -> None:
    with pytest.raises(ValueError, match="at least 16 bytes"):
        AuditLog(MemoryBackend(), key=b"short")
    with pytest.raises(ValueError, match="key id"):
        AuditLog(MemoryBackend(), key=K1, key_id="bad\nid")
    with pytest.raises(ValueError, match="require_key"):
        AuditLog(MemoryBackend(), require_key=True)
    with pytest.raises(ValueError, match="anchor_every"):
        AuditLog(MemoryBackend(), anchor_every=-1)


# -- attacks without the key -----------------------------------------------------------------


def test_chain_rebuilt_with_another_key_is_detected() -> None:
    forged = reseal_all(keyed_records(), K_EVIL)
    assert verify_records(entries(forged)).ok  # the hash chain alone cannot tell
    r = verify_records(entries(forged), keys=[K1])
    assert not r.ok and r.first_bad_seq == 0 and "unknown key id" in (r.reason or "")


def test_chain_rebuilt_reusing_the_kid_is_detected() -> None:
    recs = keyed_records()
    forged = reseal_all(recs, K_EVIL)
    for r in forged:
        r["kid"] = key_id(K1)
    r = verify_records(entries(forged), keys=[K1])
    assert not r.ok and "MAC mismatch" in (r.reason or "")


def test_stripped_macs_are_detected() -> None:
    recs = keyed_records()
    for r in recs:
        r.pop("mac")
        r.pop("kid")
    r = verify_records(entries(recs), keys=[K1])
    assert not r.ok and r.first_bad_seq == 0 and "missing MAC" in (r.reason or "")


def test_downgrade_to_version_1_is_detected_without_the_key() -> None:
    recs = keyed_records()
    tail = reseal_all(recs, None)[3:]
    downgraded = recs[:3] + [{k: v for k, v in t.items() if k != "v"} for t in tail]
    # relink the tail onto the genuine prefix
    prev = recs[2]["hash"]
    for i, t in enumerate(downgraded[3:], start=3):
        downgraded[i] = seal(t["seq"], t["ts"], t["type"], t["data"], prev)
        prev = downgraded[i]["hash"]
    r = verify_records(entries(downgraded))
    assert not r.ok and r.first_bad_seq == 3 and "version regression" in (r.reason or "")


def test_unknown_version_is_rejected() -> None:
    recs = keyed_records(2)
    recs[1]["v"] = 3
    r = verify_records(entries(recs))
    assert not r.ok and "unknown record version" in (r.reason or "")


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    n=st.integers(min_value=2, max_value=12),
    data=st.data(),
)
def test_property_any_change_to_a_keyed_chain_is_detected(n: int, data: st.DataObject) -> None:
    recs = keyed_records(n)
    victim = data.draw(st.integers(min_value=0, max_value=len(recs) - 1))
    attack = data.draw(st.sampled_from(["edit", "remove", "swap", "rebuild", "strip"]))
    forged = [dict(r) for r in recs]
    if attack == "edit":
        forged[victim]["data"] = {"forged": True}
    elif attack == "remove":
        del forged[victim]
        if not forged:
            return
    elif attack == "swap":
        other = (victim + 1) % len(forged)
        forged[victim], forged[other] = forged[other], forged[victim]
    elif attack == "rebuild":  # rewrite from the victim on, keeping links valid
        forged[victim]["data"] = {"forged": True}
        prev = forged[victim - 1]["hash"] if victim else GENESIS
        for i in range(victim, len(forged)):
            r = forged[i]
            forged[i] = seal(r["seq"], r["ts"], r["type"], r["data"], prev, key=K_EVIL)
            forged[i]["kid"] = key_id(K1)
            prev = forged[i]["hash"]
    else:
        forged[victim].pop("mac")
    removed_tail = attack == "remove" and victim == len(recs) - 1
    r = verify_records(entries(forged), keys=[K1], expect_head=recs[-1]["hash"])
    assert not r.ok, (attack, victim, removed_tail)


# -- rotation (E1) ---------------------------------------------------------------------------


def rotated_records() -> list[dict[str, Any]]:
    be = MemoryBackend()
    with AuditLog(be, key=K1) as log:
        emit_n(log, 2)
        assert log.rotate_key(K2) == key_id(K2)
        emit_n(log, 2, start=2)
        assert log.key_id == key_id(K2)
    return [dict(r) for r in be.records]


def test_rotation_record_is_sealed_with_the_old_key_and_names_the_new() -> None:
    recs = rotated_records()
    rot = next(r for r in recs if r["type"] == "audit.key_rotated")
    assert rot["kid"] == key_id(K1)
    assert rot["data"] == {"from_kid": key_id(K1), "to_kid": key_id(K2)}
    assert recs[-1]["kid"] == key_id(K2)
    assert verify_records(entries(recs), keys=[K1, K2]).ok


def test_without_the_new_key_records_after_rotation_fail() -> None:
    r = verify_records(entries(rotated_records()), keys=[K1])
    assert not r.ok and "unknown key id" in (r.reason or "")


def test_retired_key_cannot_seal_records_after_the_rotation() -> None:
    recs = rotated_records()
    i = len(recs) - 1
    prev = recs[i - 1]["hash"]
    recs[i] = seal(recs[i]["seq"], recs[i]["ts"], "decision", {"forged": 1}, prev, key=K1)
    r = verify_records(entries(recs), keys=[K1, K2])
    assert not r.ok and r.first_bad_seq == i and "is active" in (r.reason or "")


def test_rotation_needs_a_keyed_log() -> None:
    with AuditLog(MemoryBackend()) as log, pytest.raises(ValueError, match="no key to rotate"):
        log.rotate_key(K2)


def test_rotation_record_must_name_the_active_key() -> None:
    recs = keyed_records(2)
    prev = recs[-1]["hash"]
    bogus = seal(
        len(recs), "t", "audit.key_rotated", {"from_kid": "other", "to_kid": "x"}, prev, key=K1
    )
    r = verify_records(entries([*recs, bogus]), keys=[K1])
    assert not r.ok and "rotation record" in (r.reason or "")


# -- key turned on later (E2, E3) ------------------------------------------------------------


def key_turned_on_later(tmp_path: Path) -> Path:
    path = tmp_path / "a.jsonl"
    with AuditLog(path) as log:
        emit_n(log, 3)
    with AuditLog(path, key=K1) as log:
        emit_n(log, 2, start=3)
    return path


def test_strict_check_needs_the_declared_unkeyed_prefix(tmp_path: Path) -> None:
    path = key_turned_on_later(tmp_path)
    r = verify(path, keys=[K1])
    assert not r.ok and r.first_bad_seq == 0 and "missing MAC" in (r.reason or "")
    r = verify(path, keys=[K1], unkeyed_prefix=3)
    assert r.ok and r.macs_checked == 2 and r.records == 5


def test_truncating_to_the_unkeyed_prefix_is_detected(tmp_path: Path) -> None:
    path = key_turned_on_later(tmp_path)
    lines = path.read_text().splitlines()[:3]
    path.write_text("\n".join(lines) + "\n")
    r = verify(path, keys=[K1], unkeyed_prefix=3)
    assert not r.ok and r.first_bad_seq == 3 and "truncated" in (r.reason or "")


# -- reopening without the key (E4) ----------------------------------------------------------


@pytest.mark.parametrize("name", ["a.jsonl", "a.db"])
def test_reopen_without_the_key_is_recorded(
    tmp_path: Path, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / name
    with AuditLog(path, key=K1) as log:
        emit_n(log, 2)
    with AuditLog(path) as log:
        emit_n(log, 1)
    recs = list(read(path))
    missing = [r for r in recs if r["type"] == "audit.key_missing"]
    assert len(missing) == 1 and missing[0]["data"] == {"last_kid": key_id(K1)}
    assert "no key was loaded" in caplog.text
    r = verify(path, keys=[K1])
    assert not r.ok and r.first_bad_seq == missing[0]["seq"]


def test_reopen_with_another_key_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "a.jsonl"
    with AuditLog(path, key=K1) as log:
        emit_n(log, 1)
    with AuditLog(path, key=K2) as log:
        emit_n(log, 1)
    assert "without rotate_key" in caplog.text
    assert not verify(path, keys=[K1, K2]).ok


def test_sqlite_last_record_reads_the_highest_seq(tmp_path: Path) -> None:
    be = SqliteBackend(tmp_path / "a.db")
    assert be.last_record() is None
    with AuditLog(be, key=K1) as log:
        emit_n(log, 3)
    be2 = SqliteBackend(tmp_path / "a.db")
    last = be2.last_record()
    assert last is not None and last["seq"] == 3 and last["kid"] == key_id(K1)
    be2.close()


# -- unchecked MACs (E6) ---------------------------------------------------------------------


def test_verify_without_the_key_warns_and_require_mac_fails() -> None:
    recs = keyed_records(2)
    r = verify_records(entries(recs))
    assert r.ok and r.macs_unchecked == 3 and any("not checked" in w for w in r.warnings)
    r = verify_records(entries(recs), require_mac=True)
    assert not r.ok and "not checked" in (r.reason or "")


def test_require_mac_on_an_unkeyed_log_fails() -> None:
    be = MemoryBackend()
    with AuditLog(be) as log:
        emit_n(log, 2)
    r = verify_records(entries(be.records), require_mac=True)
    assert not r.ok and "not sealed with a key" in (r.reason or "")


# -- anchors (E5, E15, E16) ------------------------------------------------------------------


class Sink:
    def __init__(self, fail_first: int = 0) -> None:
        self.got: list[dict[str, Any]] = []
        self.fail_first = fail_first
        self.lock = threading.Lock()

    def __call__(self, cp: dict[str, Any]) -> None:
        with self.lock:
            if self.fail_first:
                self.fail_first -= 1
                raise ConnectionError("store down")
            self.got.append(cp)


def test_anchor_every_n_records_and_on_close() -> None:
    be, sink = MemoryBackend(), Sink()
    with AuditLog(be, key=K1, anchor=sink, anchor_every=4) as log:
        emit_n(log, 9)
    seqs = [a["seq"] for a in sink.got]
    assert seqs and seqs[-1] == be.records[-1]["seq"]  # the close checkpoint
    for a in sink.got:
        assert a["head"] == be.records[a["seq"]]["hash"] and a["kid"] == key_id(K1)
    r = verify_records(entries(be.records), keys=[K1], anchors=sink.got)
    assert r.ok and r.anchors_checked == len(sink.got)


def test_anchor_only_after_a_successful_append() -> None:
    class Flaky(MemoryBackend):
        fails = 3

        def append(self, records: list[dict[str, Any]]) -> None:
            if self.fails:
                self.fails -= 1
                raise OSError("disk")
            super().append(records)

    be, sink = Flaky(), Sink()
    with AuditLog(be, anchor=sink, anchor_every=1, retry_max_s=0.05) as log:
        emit_n(log, 3)
    assert sink.got
    for a in sink.got:  # every checkpoint names a record that was really stored
        assert be.records[a["seq"]]["hash"] == a["head"]
    assert verify_records(entries(be.records), anchors=sink.got).ok


def test_failing_anchor_destination_is_recorded_not_fatal() -> None:
    be, sink = MemoryBackend(), Sink(fail_first=1)
    with AuditLog(be, anchor=sink, anchor_every=2) as log:
        emit_n(log, 2)
        deadline = threading.Event()
        for _ in range(100):
            if any(r["type"] == "audit.anchor_error" for r in be.records):
                break
            log.emit("decision", {"tick": True})
            log.flush(1)
            deadline.wait(0.01)
    errors = [r for r in be.records if r["type"] == "audit.anchor_error"]
    # only the exception type is kept: a failed upload's message can carry a URL or token
    assert errors and errors[0]["data"]["error"] == "ConnectionError"
    assert verify_records(entries(be.records)).ok


def test_truncation_is_detected_by_an_anchor_without_the_key(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    with AuditLog(path, key=K1) as log:
        emit_n(log, 5)
    cp = anchor(path, key=K1)
    lines = path.read_text().splitlines()[:-2]
    path.write_text("\n".join(lines) + "\n")
    assert verify(path).ok  # the cut chain is still a valid chain
    r = verify(path, anchors=[cp])
    assert not r.ok and "truncated" in (r.reason or "")


def test_rebuilt_chain_is_detected_by_an_anchor_without_the_key() -> None:
    recs = keyed_records(4)
    log_id = recs[0]["data"]["log_id"]
    last = len(recs) - 1
    cp = make_anchor(log_id, last, recs[last]["hash"], "t")
    forged = reseal_all(recs, None)
    forged[last] = seal(last, "t", "decision", {"x": 1}, forged[last - 1]["hash"], version=2)
    r = verify_records(entries(forged), anchors=[cp])
    assert not r.ok and "anchor mismatch" in (r.reason or "")


def test_forged_anchor_mac_is_detected() -> None:
    recs = keyed_records(3)
    log_id = recs[0]["data"]["log_id"]
    cp = make_anchor(log_id, 2, recs[2]["hash"], "t", key=K_EVIL, kid=key_id(K1))
    r = verify_records(entries(recs), keys=[K1], anchors=[cp])
    assert not r.ok and "invalid MAC" in (r.reason or "")


def test_anchor_mac_label_differs_from_the_record_mac() -> None:
    recs = keyed_records(1)
    cp = make_anchor(recs[0]["data"]["log_id"], 0, recs[0]["hash"], "t", key=K1)
    assert cp["mac"] != recs[0]["mac"]


def test_anchors_for_other_logs_are_skipped_but_one_must_match() -> None:
    recs = keyed_records(2)
    mine = make_anchor(recs[0]["data"]["log_id"], 1, recs[1]["hash"], "t")
    other = make_anchor("someone-else", 1, "f" * 64, "t")
    r = verify_records(entries(recs), anchors=[mine, other])
    assert r.ok and any("other logs" in w for w in r.warnings)
    r = verify_records(entries(recs), anchors=[other])
    assert not r.ok and "none of the 1 anchor" in (r.reason or "")


def test_malformed_anchor_and_unknown_anchor_key() -> None:
    recs = keyed_records(2)
    log_id = recs[0]["data"]["log_id"]
    r = verify_records(entries(recs), anchors=[{"log_id": log_id, "seq": "1", "head": "x"}])
    assert not r.ok and "malformed anchor" in (r.reason or "")
    cp = make_anchor(log_id, 1, recs[1]["hash"], "t", key=K2)
    r = verify_records(entries(recs), keys=[K1], anchors=[cp])
    assert r.ok and any("MAC not checked" in w for w in r.warnings)


def test_anchor_refuses_an_empty_or_broken_log(tmp_path: Path) -> None:
    empty = tmp_path / "e.jsonl"
    empty.write_text("")
    with pytest.raises(ValueError, match="empty"):
        anchor(empty)
    path = tmp_path / "a.jsonl"
    with AuditLog(path, key=K1) as log:
        emit_n(log, 2)
    with pytest.raises(ValueError, match="broken chain"):
        anchor(path, key=K2)


def test_reopened_anchored_log_keeps_its_log_id(tmp_path: Path) -> None:
    path, sink = tmp_path / "a.jsonl", Sink()
    with AuditLog(path, anchor=sink) as log:
        emit_n(log, 1)
        first_id = log.log_id
    with AuditLog(path, anchor=sink) as log:
        emit_n(log, 1)
        assert log.log_id == first_id
    assert {a["log_id"] for a in sink.got} == {first_id}
    assert verify(path, anchors=sink.got).ok


# -- key files, config and CLI ---------------------------------------------------------------


def test_write_and_load_key(tmp_path: Path) -> None:
    p = tmp_path / "k"
    key = write_key(p)
    assert load_key(p) == key and len(key) == 32
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    with pytest.raises(FileExistsError):
        write_key(p)
    (tmp_path / "bad").write_text("not hex")
    with pytest.raises(ValueError, match="hex"):
        load_key(tmp_path / "bad")


def test_config_loads_the_key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aeon.config import ConfigError, build_gate, load_config

    write_key(tmp_path / "audit.key")
    (tmp_path / "aeon.toml").write_text(
        '[aeon]\nmode = "enforce"\n[aeon.audit]\npath = "a.jsonl"\nkey_file = "audit.key"\n'
        "require_key = true\n"
    )
    monkeypatch.delenv("AEON_AUDIT_KEY_FILE", raising=False)
    monkeypatch.delenv("AEON_AUDIT", raising=False)
    cfg = load_config(tmp_path / "aeon.toml")
    assert cfg.audit_key_path() == tmp_path / "audit.key" and cfg.audit_require_key
    gate = build_gate(cfg)
    assert gate.audit is not None and gate.audit.key_id == key_id(load_key(tmp_path / "audit.key"))
    gate.audit.close()

    cfg.audit_key_file = None
    with pytest.raises(ConfigError, match="require_key"):
        build_gate(cfg)
    cfg.audit_key_file = str(tmp_path / "missing.key")
    with pytest.raises(ConfigError, match="audit key file"):
        build_gate(cfg)
    monkeypatch.setenv("AEON_AUDIT_KEY_FILE", str(tmp_path / "env.key"))
    assert load_config(tmp_path / "aeon.toml").audit_key_file == str(tmp_path / "env.key")


def test_cli_keygen_verify_and_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AEON_AUDIT_KEY_FILE", raising=False)
    assert main(["audit", "keygen", "--out", "k1"]) == 0
    assert main(["audit", "keygen", "--out", "k1"]) == 1
    key = load_key(tmp_path / "k1")
    with AuditLog(tmp_path / "a.jsonl", key=key) as log:
        emit_n(log, 3)
    capsys.readouterr()

    assert main(["audit", "verify", "--file", "a.jsonl", "--key-file", "k1"]) == 0
    assert "4 MACs valid" in capsys.readouterr().out
    assert main(["audit", "verify", "--file", "a.jsonl", "--require-mac"]) == 1
    assert "not checked" in capsys.readouterr().out

    assert main(["audit", "anchor", "--file", "a.jsonl", "--key-file", "k1", "-o", "anc"]) == 0
    cp = json.loads(capsys.readouterr().out)
    assert cp["seq"] == 3 and cp["kid"] == key_id(key)
    args = ["audit", "verify", "--file", "a.jsonl", "--key-file", "k1", "--anchors", "anc"]
    assert main(args) == 0
    assert "1 anchors match" in capsys.readouterr().out

    lines = (tmp_path / "a.jsonl").read_text().splitlines()[:-1]
    (tmp_path / "a.jsonl").write_text("\n".join(lines) + "\n")
    assert main(args) == 1
    assert "truncated" in capsys.readouterr().out

    (tmp_path / "bad.anc").write_text("{nope\n")
    assert main(["audit", "verify", "--file", "a.jsonl", "--anchors", "bad.anc"]) == 1
    assert main(["audit", "verify", "--file", "a.jsonl", "--key-file", "nope"]) == 1


def test_cli_verify_uses_the_configured_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AEON_AUDIT_KEY_FILE", raising=False)
    monkeypatch.delenv("AEON_AUDIT", raising=False)
    key = write_key(tmp_path / "audit.key")
    (tmp_path / "aeon.toml").write_text('[aeon.audit]\npath = "a.jsonl"\nkey_file = "audit.key"\n')
    with AuditLog(tmp_path / "a.jsonl", key=key) as log:
        emit_n(log, 2)
    capsys.readouterr()
    assert main(["audit", "verify", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["macs_checked"] == 3


def test_doctor_reports_the_audit_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AEON_AUDIT", raising=False)
    toml = tmp_path / "aeon.toml"

    def doctor() -> dict[str, dict[str, Any]]:
        capsys.readouterr()
        main(["doctor", "--json"])
        return {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}

    toml.write_text('[aeon.audit]\npath = "a.jsonl"\n')
    assert doctor()["audit key"]["status"] == "warn"
    toml.write_text('[aeon.audit]\npath = "a.jsonl"\nrequire_key = true\n')
    assert doctor()["audit key"]["status"] == "fail"
    toml.write_text('[aeon.audit]\npath = "a.jsonl"\nkey_file = "nope.key"\n')
    assert doctor()["audit key"]["status"] == "fail"

    key = write_key(tmp_path / "audit.key")
    toml.write_text('[aeon.audit]\npath = "a.jsonl"\nkey_file = "audit.key"\n')
    with AuditLog(tmp_path / "a.jsonl", key=key) as log:
        emit_n(log, 2)
    by = doctor()
    assert by["audit key"]["status"] == "ok"
    assert (
        by["audit chain"]["status"] == "warn" and "MACs not checked" in by["audit chain"]["detail"]
    )


def test_opening_record_does_not_look_out_of_order() -> None:
    be = MemoryBackend()
    with AuditLog(be, key=K1) as log:
        emit_n(log, 3)
    assert be.records[0]["ts"] <= be.records[1]["ts"]
    assert verify_records(entries(be.records), keys=[K1]).warnings == []


# -- review fixes ----------------------------------------------------------------------------


def test_back_to_back_rotations_verify() -> None:
    k3 = bytes(range(64, 96))
    be = MemoryBackend()
    with AuditLog(be, key=K1) as log:
        log.emit("decision", {"i": 0})
        log.rotate_key(K2)
        log.rotate_key(k3)  # queued before the writer applied the first one
        emit_n(log, 1, start=1)
    rots = [r["data"] for r in be.records if r["type"] == "audit.key_rotated"]
    assert rots == [
        {"from_kid": key_id(K1), "to_kid": key_id(K2)},
        {"from_kid": key_id(K2), "to_kid": key_id(k3)},
    ]
    assert verify_records(entries(be.records), keys=[K1, K2, k3]).ok


def test_rotation_on_a_closed_log_raises() -> None:
    log = AuditLog(MemoryBackend(), key=K1)
    log.close()
    with pytest.raises(RuntimeError, match="not queued"):
        log.rotate_key(K2)


def test_outage_trimming_never_drops_a_rotation() -> None:
    class Down(MemoryBackend):
        up = threading.Event()

        def append(self, records: list[dict[str, Any]]) -> None:
            if not self.up.is_set():
                raise OSError("down")
            super().append(records)

    be = Down()
    log = AuditLog(be, key=K1, maxsize=50, batch=4, retry_max_s=0.01)
    log.rotate_key(K2)
    for i in range(200):
        log.emit("decision", {"i": i})
    deadline = threading.Event()
    deadline.wait(0.3)
    be.up.set()
    log.flush(5)
    log.close()
    assert any(r["type"] == "audit.key_rotated" for r in be.records)
    assert be.records[-1]["kid"] == key_id(K2)
    assert verify_records(entries(be.records), keys=[K1, K2]).ok


def test_failing_anchor_with_anchor_every_1_does_not_feed_itself() -> None:
    def broken(cp: dict[str, Any]) -> None:
        raise ConnectionError("down")

    be = MemoryBackend()
    with AuditLog(be, anchor=broken, anchor_every=1) as log:
        emit_n(log, 3)
        threading.Event().wait(0.3)
        log.flush(2)
        settled = len(be.records)
        threading.Event().wait(0.3)
        log.flush(2)
        assert len(be.records) == settled
    errors = [r for r in be.records if r["type"] == "audit.anchor_error"]
    assert 1 <= len(errors) <= 4


def test_malformed_anchor_seq_types_fail_cleanly() -> None:
    recs = keyed_records(1)
    log_id = recs[0]["data"]["log_id"]
    for seq in ([1], {"a": 1}, None, True):
        r = verify_records(entries(recs), anchors=[{"log_id": log_id, "seq": seq, "head": "x"}])
        assert not r.ok and "malformed anchor" in (r.reason or "")


def test_head_read_failure_retries_the_reopen_checks(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    with AuditLog(path, key=K1) as log:
        emit_n(log, 1)

    from aeon.audit import JsonlBackend

    class Flaky(JsonlBackend):
        fails = 1

        def last_record(self) -> dict[str, Any] | None:
            if self.fails:
                self.fails -= 1
                raise OSError("transient")
            return super().last_record()

    with AuditLog(Flaky(path), retry_max_s=0.01) as log:
        emit_n(log, 1, start=1)
    assert [r["type"] for r in read(path)].count("audit.key_missing") == 1


def test_cli_anchor_on_a_rotated_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "k1").write_text(K1.hex())
    (tmp_path / "k2").write_text(K2.hex())
    with AuditLog(tmp_path / "a.jsonl", key=K1) as log:
        emit_n(log, 1)
        log.rotate_key(K2)
        emit_n(log, 1, start=1)
    capsys.readouterr()
    base = ["audit", "anchor", "--file", "a.jsonl", "--key-file", "k1", "--key-file", "k2"]
    assert main(base) == 0
    cp = json.loads(capsys.readouterr().out)
    assert cp["kid"] == key_id(K2)
    assert verify(tmp_path / "a.jsonl", keys=[K1, K2], anchors=[cp]).ok
    assert main([*base, "-o", str(tmp_path / "no" / "dir" / "x")]) == 1
    with pytest.raises(SystemExit):
        main(["audit", "verify", "--file", "a.jsonl", "--unkeyed-prefix", "-1"])


def test_env_key_file_is_relative_to_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aeon.config import load_config

    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "aeon.toml").write_text("[aeon]\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AEON_AUDIT_KEY_FILE", "k")
    cfg = load_config(sub / "aeon.toml")
    assert cfg.audit_key_path() == (tmp_path / "k").resolve()


@pytest.mark.parametrize("bad", ["\u00e9" * 64, 12, None])
def test_malformed_record_mac_fails_cleanly(bad: object) -> None:
    recs = keyed_records(3)
    recs[1]["mac"] = bad
    r = verify_records(entries(recs), keys=[K1])
    assert not r.ok and r.first_bad_seq == 1 and "MAC mismatch" in (r.reason or "")


def test_non_ascii_anchor_mac_fails_cleanly() -> None:
    recs = keyed_records(3)
    cp = make_anchor(recs[0]["data"]["log_id"], 2, recs[2]["hash"], "t", key=K1)
    cp["mac"] = "\u00e9" * 64
    r = verify_records(entries(recs), keys=[K1], anchors=[cp])
    assert not r.ok and "invalid MAC" in (r.reason or "")


def test_reopen_without_the_key_stays_version_2(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    with AuditLog(path, key=K1) as log:
        emit_n(log, 2)
    with AuditLog(path) as log:
        emit_n(log, 2)
    recs = list(read(path))
    assert all(r.get("v") == 2 for r in recs)
    r = verify(path)  # a keyless reader sees an intact chain and unchecked MACs
    assert r.ok and r.macs_unchecked > 0
    missing = next(r for r in recs if r["type"] == "audit.key_missing")
    keyed = verify(path, keys=[K1])
    assert not keyed.ok and keyed.first_bad_seq == missing["seq"]
    assert "missing MAC" in (keyed.reason or "")


def test_unkeyed_unanchored_log_keeps_version_1_shape(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    with AuditLog(path) as log:
        emit_n(log, 2)
    with AuditLog(path) as log:
        emit_n(log, 1)
    assert all("v" not in r and "mac" not in r for r in read(path))


@pytest.mark.parametrize("kid", ["abc\n", "a b", "", "x" * 65])
def test_invalid_key_ids_are_rejected(kid: str) -> None:
    with pytest.raises(ValueError):
        AuditLog(MemoryBackend(), key=K1, key_id=kid)


def test_rotation_to_the_active_key_id_is_rejected() -> None:
    with AuditLog(MemoryBackend(), key=K1, key_id="main") as log, pytest.raises(ValueError):
        log.rotate_key(K2, key_id="main")
    with AuditLog(MemoryBackend(), key=K1) as log, pytest.raises(ValueError, match="active"):
        log.rotate_key(K1)


def test_last_anchor_is_kept_when_the_destination_is_stuck_at_close() -> None:
    release = threading.Event()
    got: list[dict[str, Any]] = []

    def stuck(cp: dict[str, Any]) -> None:
        got.append(cp)
        release.wait(5)

    be = MemoryBackend()
    log = AuditLog(be, anchor=stuck, anchor_every=1)
    emit_n(log, 1)
    log.flush(1)
    emit_n(log, 2)
    log.close(timeout=0.3)
    release.set()
    assert log.last_anchor is not None
    assert log.last_anchor["seq"] == be.records[-1]["seq"]
    assert log.last_anchor["head"] == be.records[-1]["hash"]
    assert log.stats.last_error == "last anchor not delivered before close"


def test_last_anchor_delivered_on_close_leaves_no_error() -> None:
    be, sink = MemoryBackend(), Sink()
    with AuditLog(be, anchor=sink) as log:
        emit_n(log, 3)
    assert log.last_anchor is not None and log.stats.last_error is None
    assert log.last_anchor["seq"] == be.records[-1]["seq"]


def test_last_anchor_failed_on_close_is_reported() -> None:
    def boom(cp: dict[str, Any]) -> None:
        raise OSError("upload failed")

    be = MemoryBackend()
    with AuditLog(be, anchor=boom) as log:
        emit_n(log, 2)
    assert log.last_anchor is not None
    assert log.last_anchor["seq"] == be.records[-1]["seq"]
    assert log.stats.last_error == "last anchor not delivered before close"


def test_undelivered_anchor_does_not_hide_unwritten_events() -> None:
    release = threading.Event()

    class Slow(MemoryBackend):
        def append(self, records: list[dict[str, Any]]) -> None:
            if self.records:  # the first batch goes through, the next one hangs
                release.wait(5)
            super().append(records)

    def stuck(cp: dict[str, Any]) -> None:
        release.wait(5)

    be = Slow()
    log = AuditLog(be, anchor=stuck, anchor_every=1)
    emit_n(log, 1)
    log.emit("decision", {"i": 1})
    log.emit("decision", {"i": 2})
    log.close(timeout=0.3)
    release.set()
    assert log.stats.dropped > 0
    assert log.stats.last_error is not None
    assert "closed with unwritten events" in log.stats.last_error
    assert "last anchor not delivered before close" in log.stats.last_error
