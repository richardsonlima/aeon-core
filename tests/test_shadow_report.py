from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aeon.audit import AuditLog, NoiseRule, load_noise, read, render_shadow_markdown, shadow_report
from aeon.axioms import Action, Gate, Level
from aeon.axioms.builtin import deny_tools, require_approval
from aeon.cli.main import main


def _write_log(path: Path) -> list[str]:
    """A shadow run with every verdict, then one enforced decision. Returns decision ids."""
    ids = []
    with AuditLog(path) as log:
        shadow = Gate(
            [
                deny_tools(["delete_files"]),
                require_approval(["send_email"]),
                deny_tools(["search"], level=Level.ALERT, name="noisy_search"),
            ],
            mode="shadow",
            audit=log,
        )
        for tool, agent in [
            ("read_file", "ops"),
            ("delete_files", "ops"),
            ("delete_files", "cleaner"),
            ("send_email", "ops"),
            ("search", "ops"),
        ]:
            ids.append(shadow.decide(Action(tool, {"x": 1}, agent=agent)).id)
        approved = Action("send_email", {"x": 2}, agent="ops").with_approval()
        ids.append(shadow.decide(approved).id)
        enforce = Gate([deny_tools(["delete_files"])], mode="enforce", audit=log)
        ids.append(enforce.decide(Action("delete_files", {}, agent="other")).id)
    return ids


def test_counts_what_enforce_would_have_stopped(tmp_path: Path) -> None:
    p = tmp_path / "audit.jsonl"
    ids = _write_log(p)
    r = shadow_report(read(str(p)))
    t = r["totals"]
    assert t["decisions"] == 7 and t["shadow"] == 6
    assert t["block"] == 2 and t["pause"] == 1 and t["stopped"] == 3
    assert t["alert"] == 1 and t["noise"] == 0
    assert t["enforced"] == 1 and t["enforced_denied"] == 1
    assert [i["decision_id"] for i in r["items"]] == [ids[1], ids[2], ids[3]]
    assert {row["name"]: row["stopped"] for row in r["by_axiom"]} == {
        "deny_tools": 2,
        "require_approval": 1,
    }
    assert {row["name"]: row["stopped"] for row in r["by_agent"]} == {"ops": 2, "cleaner": 1}
    assert r["by_boundary"] == [{"name": "local", "stopped": 3, "noise": 0}]


def test_items_point_back_to_the_audit_record(tmp_path: Path) -> None:
    p = tmp_path / "audit.jsonl"
    _write_log(p)
    by_seq = {rec["seq"]: rec for rec in read(str(p))}
    for item in shadow_report(read(str(p)))["items"]:
        rec = by_seq[item["seq"]]
        assert rec["type"] == "decision"
        assert rec["data"]["decision_id"] == item["decision_id"]
        assert rec["data"]["enforced"] is False


def test_noise_rules_mark_without_dropping(tmp_path: Path) -> None:
    p = tmp_path / "audit.jsonl"
    ids = _write_log(p)
    noise = load_noise(
        [
            {"axiom": "deny_tools", "agent": "cleaner", "reason": "nightly cleanup"},
            {"decision_id": ids[3]},
        ]
    )
    r = shadow_report(read(str(p)), noise=noise)
    assert r["totals"]["stopped"] == 3 and r["totals"]["noise"] == 2
    marked = {i["decision_id"]: i["noise_reason"] for i in r["items"] if i["noise"]}
    assert marked == {ids[2]: "nightly cleanup", ids[3]: None}
    rows = {row["name"]: row for row in r["by_axiom"]}
    assert rows["deny_tools"] == {"name": "deny_tools", "stopped": 2, "noise": 1}


def test_noise_axiom_must_be_the_one_that_stops() -> None:
    d = {
        "verdict": "BLOCK",
        "findings": [
            {"axiom": "a", "level": "ALERT", "reason": ""},
            {"axiom": "b", "level": "BLOCK", "reason": ""},
        ],
    }
    assert NoiseRule(axiom="b").matches(d)
    assert not NoiseRule(axiom="a").matches(d)


def _two_axioms() -> dict[str, Any]:
    return {
        "type": "decision",
        "seq": 1,
        "data": {
            "decision_id": "d1",
            "agent": "a",
            "tool": "t",
            "verdict": "BLOCK",
            "enforced": False,
            "findings": [
                {"axiom": "budget", "level": "BLOCK", "reason": ""},
                {"axiom": "paths", "level": "BLOCK", "reason": ""},
            ],
        },
    }


def test_an_axiom_rule_does_not_hide_another_axiom_that_stops() -> None:
    one = load_noise([{"axiom": "budget", "reason": "noisy"}])
    r = shadow_report([_two_axioms()], noise=one)
    assert r["totals"]["noise"] == 0 and not r["items"][0]["noise"]
    both = load_noise([{"axiom": "budget", "reason": "x"}, {"axiom": "paths", "reason": "y"}])
    r = shadow_report([_two_axioms()], noise=both)
    assert r["totals"]["noise"] == 1 and r["items"][0]["noise_reason"] == "x; y"
    whole = load_noise([{"tool": "t", "reason": "tool reviewed"}])
    assert shadow_report([_two_axioms()], noise=whole)["totals"]["noise"] == 1


@pytest.mark.parametrize(
    "entry",
    [
        {},
        {"reason": "x"},
        {"tool": 3},
        {"tool": "a", "extra": "b"},
        "delete_files",
        {"tool": ""},
        {"axiom": "", "tool": "t"},
    ],
)
def test_bad_noise_entries_are_rejected(entry: Any) -> None:
    with pytest.raises(ValueError):
        load_noise([entry])


def test_empty_log_and_records_of_other_kinds() -> None:
    r = shadow_report([{"type": "result", "data": {}}, {"type": "decision", "data": None}])
    assert r["totals"]["decisions"] == 0 and r["items"] == []
    md = render_shadow_markdown(r)
    assert "| Evaluated in shadow mode | 0 |" in md


def test_max_items_caps_the_list_not_the_counts(tmp_path: Path) -> None:
    p = tmp_path / "audit.jsonl"
    _write_log(p)
    r = shadow_report(read(str(p)), max_items=1)
    assert len(r["items"]) == 1 and r["items_truncated"]
    assert r["totals"]["stopped"] == 3
    assert "Only the first 1 are listed" in render_shadow_markdown(r)


def test_markdown_escapes_table_cells() -> None:
    rec = {
        "type": "decision",
        "seq": 1,
        "ts": "t",
        "data": {
            "decision_id": "d1",
            "agent": "a|b",
            "tool": "x\ny",
            "verdict": "BLOCK",
            "enforced": False,
            "findings": [{"axiom": "ax", "level": "BLOCK", "reason": "r|s"}],
        },
    }
    md = render_shadow_markdown(shadow_report([rec]))
    assert "| a\\|b | x y |" in md and "r\\|s" in md


def test_markdown_neutralises_html_links_and_code_spans() -> None:
    rec = _two_axioms()
    rec["data"]["agent"] = "<img src=x>"
    rec["data"]["tool"] = "[click](http://x)\r\nnext"
    rec["data"]["decision_id"] = "a`b"
    md = render_shadow_markdown(shadow_report([rec]))
    assert "\\<img src=x\\>" in md and " <img" not in md
    assert "\\[click\\](http://x) next" in md
    assert "`a'b`" in md
    rec["data"]["decision_id"] = None
    assert "| - |" in render_shadow_markdown(shadow_report([rec]))


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    o = capsys.readouterr()
    return code, o.out, o.err


def test_cli_prints_markdown_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = tmp_path / "audit.jsonl"
    _write_log(p)
    code, out, _ = run(capsys, "audit", "shadow-report", "--file", str(p))
    assert code == 0
    assert "| Would have been stopped in enforce mode | 3 |" in out
    assert "chain intact, " in out
    code, out, _ = run(capsys, "audit", "shadow-report", "--file", str(p), "--json")
    data = json.loads(out)
    assert code == 0 and data["totals"]["stopped"] == 3 and data["source"] == str(p)


def test_cli_writes_a_file_with_noise(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = tmp_path / "audit.jsonl"
    _write_log(p)
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps([{"tool": "send_email", "reason": "reviewed"}]))
    dest = tmp_path / "report.md"
    code, _, err = run(
        capsys, "audit", "shadow-report", "--file", str(p), "--noise", str(noise), "-o", str(dest)
    )
    assert code == 0 and "wrote the shadow report" in err
    text = dest.read_text("utf-8")
    assert "| ... of the stopped, marked as known noise | 1 |" in text
    assert "yes: reviewed" in text


def test_cli_rejects_a_bad_noise_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = tmp_path / "audit.jsonl"
    _write_log(p)
    noise = tmp_path / "noise.json"
    noise.write_text(json.dumps({"tool": "x"}))
    code, _, err = run(capsys, "audit", "shadow-report", "--file", str(p), "--noise", str(noise))
    assert code != 0 and "noise file" in err


def test_cli_fails_on_a_broken_chain(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = tmp_path / "audit.jsonl"
    _write_log(p)
    lines = p.read_text("utf-8").splitlines()
    rec = json.loads(lines[1])
    rec["data"]["verdict"] = "GO"
    lines[1] = json.dumps(rec)
    p.write_text("\n".join(lines) + "\n", "utf-8")
    code, out, _ = run(capsys, "audit", "shadow-report", "--file", str(p))
    assert code == 1 and "BROKEN at seq" in out


def test_cli_says_when_macs_were_not_checked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = tmp_path / "audit.jsonl"
    with AuditLog(p, key=bytes(range(32))) as log:
        Gate([deny_tools(["rm"])], mode="shadow", audit=log).decide(Action("rm", agent="a"))
    code, out, _ = run(capsys, "audit", "shadow-report", "--file", str(p), "--json")
    data = json.loads(out)
    assert code == 0 and data["integrity_ok"] and data["macs_unchecked"] > 0
    assert "MACs not checked (pass --key-file)" in data["integrity"]
    key = tmp_path / "k"
    key.write_text(bytes(range(32)).hex())
    code, out, _ = run(capsys, "audit", "shadow-report", "--file", str(p), "--key-file", str(key))
    assert code == 0 and "MACs valid" in out and "not checked" not in out


def test_cli_without_a_log(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "audit", "shadow-report", "--file", str(tmp_path / "none.jsonl"))
    assert code != 0 and "no audit log" in err


def test_max_items_zero_still_says_the_list_was_cut(tmp_path: Path) -> None:
    p = tmp_path / "audit.jsonl"
    _write_log(p)
    r = shadow_report(read(str(p)), max_items=0)
    assert r["items"] == [] and r["items_truncated"]
    md = render_shadow_markdown(r)
    assert "Only the first 0 are listed" in md
    assert "Decisions that would have been stopped" not in md


def test_markdown_says_axiom_counts_overlap() -> None:
    md = render_shadow_markdown(shadow_report([_two_axioms()]))
    assert "counts once under each of them" in md


def _shadow_rm(log: AuditLog) -> None:
    Gate([deny_tools(["rm"])], mode="shadow", audit=log).decide(Action("rm", agent="a"))


def test_cli_checks_a_log_that_turned_the_key_on_later(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = tmp_path / "audit.jsonl"
    with AuditLog(p) as log:
        _shadow_rm(log)
    prefix = len(p.read_text("utf-8").splitlines())
    with AuditLog(p, key=bytes(range(32))) as log:
        _shadow_rm(log)
    key = tmp_path / "k"
    key.write_text(bytes(range(32)).hex())
    base = ["audit", "shadow-report", "--file", str(p), "--key-file", str(key), "--json"]
    code, out, _ = run(capsys, *base)
    assert code == 1 and not json.loads(out)["integrity_ok"]
    code, out, _ = run(capsys, *base, "--unkeyed-prefix", str(prefix))
    data = json.loads(out)
    assert code == 0 and data["integrity_ok"] and data["totals"]["stopped"] == 2


def test_cli_require_mac_and_expect_head(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = tmp_path / "audit.jsonl"
    with AuditLog(p) as log:
        _shadow_rm(log)
    base = ["audit", "shadow-report", "--file", str(p)]
    assert run(capsys, *base)[0] == 0
    assert run(capsys, *base, "--require-mac")[0] == 1
    assert run(capsys, *base, "--expect-head", "0" * 64)[0] == 1


def test_cli_reports_an_unwritable_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = tmp_path / "audit.jsonl"
    _write_log(p)
    dest = tmp_path / "no" / "dir" / "report.md"
    code, _, err = run(capsys, "audit", "shadow-report", "--file", str(p), "-o", str(dest))
    assert code != 0 and "cannot write" in err and "Traceback" not in err
