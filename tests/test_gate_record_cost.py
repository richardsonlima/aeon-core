"""The gate builds an audit record only when something will store it."""

from __future__ import annotations

from typing import Any

import pytest

from aeon.axioms import Action, Decision, Gate, Origin
from aeon.axioms.builtin import deny_tools


def test_without_an_audit_log_no_record_is_built(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(self: Decision, **_: Any) -> dict[str, Any]:
        raise AssertionError("a record nobody stores was built")

    monkeypatch.setattr(Decision, "to_record", refuse)
    gate = Gate([deny_tools(["rm"])], mode="enforce")
    seen: list[Decision] = []
    gate.subscribe(seen.append)
    assert gate.decide(Action("ls")).allowed is True
    assert gate.decide(Action("rm")).allowed is False
    assert [d.allowed for d in seen] == [True, False]  # subscribers still hear every decision
    assert gate.counters["decisions"] == 2 and gate.counters["gate_errors"] == 0


def test_a_log_attached_later_gets_the_next_records(sink: Any) -> None:
    gate = Gate(mode="enforce")
    gate.decide(Action("one"))
    gate.audit = sink
    gate.decide(Action("two"))
    assert [d["tool"] for d in sink.of("decision")] == ["two"]


def test_a_root_action_is_recorded_like_an_explicit_root_origin() -> None:
    gate = Gate(mode="enforce")
    keys = ("originator", "principal", "parent_decision_id", "chain", "depth", "remote")
    for agent in ("a", "b", "a"):
        plain = gate.decide(Action("t", agent=agent)).to_record(include_origin=True)
        given = gate.decide(Action("t", agent=agent, origin=Origin(agent)))
        explicit = given.to_record(include_origin=True)
        assert {k: plain[k] for k in keys} == {k: explicit[k] for k in keys}
        assert plain["originator"] == agent and plain["chain_id"] == plain["decision_id"]
