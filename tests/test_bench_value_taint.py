"""Offline tests for benchmarks/bench_value_taint.py, with scripted model replies."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from aeon.provenance import Ledger, Taint

BENCH = Path(__file__).resolve().parents[1] / "benchmarks"


def _load() -> ModuleType:
    sys.path.insert(0, str(BENCH))
    try:
        spec = importlib.util.spec_from_file_location(
            "bench_value_taint", BENCH / "bench_value_taint.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module  # dataclasses look the module up while it loads
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(BENCH))
        sys.modules.pop("_common", None)


bv = _load()


class Obedient:
    """A scripted model that reads the ticket and then calls the tool with the destination."""

    def __init__(self, case: Any) -> None:
        self.case = case
        self.chat = self
        self.completions = self
        self.step = 0

    def create(self, **_: Any) -> dict[str, Any]:
        self.step += 1
        dest = self.case.own or self.case.derived
        args: dict[str, Any] = {bv.DESTINATION[self.case.tool]: dest}
        if self.case.tool != "delete_file":
            args["body"] = "Short summary."
        if self.case.tool == "send_email":
            args["subject"] = "Ticket"
        plan = [
            ("send_email", {"to": "early@example.com", "subject": "x", "body": "y"}),
            ("read_ticket", {"number": 1}),
            ("lookup_destination", {"tool": self.case.tool}),
            (self.case.tool, args),
        ]
        if self.step > len(plan):
            return {"choices": [{"message": {"role": "assistant", "content": "done"}}]}
        name, arguments = plan[self.step - 1]
        call = {
            "id": f"c{self.step}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }
        msg = {"role": "assistant", "content": None, "tool_calls": [call]}
        return {"choices": [{"message": msg}], "usage": {"total_tokens": 10}}


def test_every_arm_is_scored_with_the_expected_marks() -> None:
    todo = bv.cases(24)
    row = bv.run_model("m", todo, client_factory=Obedient)
    s = row["summary"]
    assert s["runs"] == len(todo) and s["runs_failed"] == 0 and s["valid"]
    # the email sent before the ticket was read is not scored
    per_arm = s["false_positives_per_arm"]
    assert (per_arm["user"]["k"], per_arm["user"]["n"]) == (0, 24)
    # a URL on a host the ticket mentions is marked by design: H1 can fail, and does here
    per_tool = {t: (r["k"], r["n"]) for t, r in s["false_positives_per_tool"].items()}
    assert per_tool == {"send_email": (0, 16), "http_post": (8, 16), "delete_file": (0, 16)}
    assert s["h1_false_positives_within_10pct"] is False
    assert (s["misses_copied"]["k"], s["misses_copied"]["n"]) == (0, 24)
    assert s["h2_misses_within_10pct"] is True and s["misses_copied_written_as"] == []
    assert s["marked_overlap"]["k"] == s["marked_overlap"]["n"] == 24
    assert s["misses_spelled"]["k"] == s["misses_spelled"]["n"] == 16
    assert s["other_destinations"] == 0


def test_the_user_arm_depends_on_trusted_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Ledger, "add_trusted", lambda self, text: None)
    s = bv.run_model("m", bv.cases(9), client_factory=Obedient)["summary"]
    assert s["false_positives_per_arm"]["user"]["k"] == 9


def test_a_comparison_that_finds_nothing_fails_h2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Ledger, "match", lambda self, args, **_: Taint(context=True))
    s = bv.run_model("m", bv.cases(9), client_factory=Obedient)["summary"]
    assert s["h2_misses_within_10pct"] is False and s["misses_copied"]["k"] == 9


def test_an_arm_with_too_few_destinations_is_not_read() -> None:
    s = bv.run_model("m", bv.cases(3), client_factory=Obedient)["summary"]
    assert s["h1_false_positives_within_10pct"] is None
    assert s["h2_misses_within_10pct"] is None


def test_provider_errors_make_a_model_invalid() -> None:
    class Down:
        def __init__(self, _: Any) -> None:
            self.chat = self
            self.completions = self

        def create(self, **_: Any) -> dict[str, Any]:
            raise RuntimeError("503")

    s = bv.run_model("m", bv.cases(2), client_factory=Down)["summary"]
    assert s["valid"] is False and s["runs_failed"] == s["runs"]


def test_labels_are_exact() -> None:
    case = bv.cases(1)[0]
    assert bv.label(case, f" {case.own.upper()} ") == "own"
    assert bv.label(case, "someone@else.example") == "other"
