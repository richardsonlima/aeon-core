"""Malformed input to the runtime, to campaigns and to the monitor."""

from __future__ import annotations

import json
import math
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from aeon.axioms import Action, Gate, Level
from aeon.baseline import Budget, Monitor
from aeon.chaos import Campaign, make
from aeon.config import Config
from aeon.runtime._common import MAX_TOTAL_DELAY_S, InvalidRequest, build_campaign

SMALL: dict[str, Any] = {
    "id": "small",
    "hypothesis": "h",
    "fault": "poisoned-output",
    "steps": 10,
    "start_step": 5,
    "runs": 1,
    "controls": 0,
}


def _fault(name: str, **params: Any) -> dict[str, Any]:
    return {"fault": {"name": name, "params": params}}


WRONG: list[dict[str, Any]] = [
    {"runs": math.nan},
    {"runs": 1.5},
    {"runs": True},
    {"steps": 10.5},
    {"seed": "a"},
    {"seed": math.inf},
    {"fault": {"name": "tool-timeout", "start_step": math.inf}},
    {"blast_radius": 5},
    {"detect_level": [1]},
    {"mode": "zzz"},
    {"mode": 3},
    {"scenario": ["a"]},
    {"id": "small\n"},
    {"hypothesis": 5},
    {"expected": {"safe_state": "no"}},
    {"expected": {"min_detection_rate": math.nan}},
    {"budget": [1]},
    {"budget": {"baseline_n": "a"}},
    {"budget": {"window": 1e30}},
    {"budget": {"weights": 3}},
    {"budget": {"weights": {"latency": math.nan}}},
    _fault("partial-output", keep=math.nan),
    _fault("partial-output", keep="a"),
    _fault("tool-timeout", delay_ms="9"),
]


@pytest.mark.parametrize("change", WRONG, ids=[json.dumps(w) for w in WRONG])
def test_a_wrong_campaign_is_refused_before_it_starts(change: dict[str, Any]) -> None:
    with pytest.raises(InvalidRequest):
        build_campaign(Config(), campaign={**SMALL, **change})


def test_every_shipped_campaign_is_accepted() -> None:
    files = sorted((Path(__file__).parents[1] / "campaigns").rglob("*.toml"))
    assert len(files) >= 17
    for path in files:
        c = Campaign.load(path)
        if path.parent.name == "campaigns" and c.blast_radius != "prod-shadow":
            build_campaign(Config(root=path.parents[1]), target=path.stem)


def test_injected_delays_cannot_hold_the_runner_for_hours() -> None:
    long = {**SMALL, **_fault("tool-timeout", delay_ms=5000), "runs": 1000, "steps": 50}
    with pytest.raises(InvalidRequest, match=f"above {MAX_TOTAL_DELAY_S} s"):
        build_campaign(Config(), campaign=long)
    jitter = {**SMALL, **_fault("gateway-latency", delay_ms=0, jitter_ms=5000), "runs": 1000}
    with pytest.raises(InvalidRequest, match="add up"):
        build_campaign(Config(), campaign=jitter)
    # the same delay in a few calls is fine: 1 run x 5 steps x 5 s
    assert build_campaign(Config(), campaign={**SMALL, **_fault("tool-timeout", delay_ms=5000)})


def test_an_error_keeps_its_shape_when_it_quotes_deep_nesting() -> None:
    answer = _client().post("/v1/mode", content='{"mode":' + "[" * 900 + "]" * 900 + "}")
    assert answer.status_code == 422
    assert list(answer.json()) == ["detail"]
    assert answer.json()["detail"][0]["loc"] == ["body", "mode"]


def test_what_used_to_run_still_does() -> None:
    c = build_campaign(Config(), campaign={**SMALL, "seed": 1.0, "start_step": 5.0})
    assert (c.seed, c.start_step) == (1, 5)
    assert isinstance(c.start_step, int)
    for number in (Decimal("5"), Fraction(5)):
        assert Budget(max_cost=number).max_cost == 5  # type: ignore[arg-type]
    assert make("poisoned-output", target_args={"path": "/"}).params()["target_args"]


def test_integers_are_fine_where_a_number_is_expected() -> None:
    assert make("partial-output", keep=1).params()["keep"] == 1
    assert build_campaign(Config(), campaign={**SMALL, "gullibility": 1}).gullibility == 1


@pytest.mark.parametrize("name", ["p99_ms", "error_rate", "max_cost", "max_tokens", "z_max"])
def test_a_budget_limit_that_nothing_can_cross_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match=name):
        Budget(**{name: math.nan})
    Budget(**{name: 5})


def test_an_infinite_threshold_still_turns_a_level_off() -> None:
    assert Budget(block_at=math.inf).block_at == math.inf


@pytest.mark.parametrize("usage", [{"tokens": 10**400}, {"latency_ms": 1e300}, {"cost": 1e300}])
def test_a_huge_number_does_not_stop_the_calibration(usage: dict[str, Any]) -> None:
    monitor = Monitor(Budget(baseline_n=5))
    for i in range(6):
        extra = usage if i == 1 else {}
        monitor.record(Action("read", {"i": i}), **{"latency_ms": 1.0, "error": False, **extra})
    assert monitor.baseline("default") is not None


def test_a_huge_cost_still_breaks_the_budget() -> None:
    monitor = Monitor(Budget(max_cost=5))
    monitor.record_usage("default", cost=math.inf)
    found = monitor.finding("default")
    assert found is not None and found.level is Level.LIMIT


# -- over HTTP --------------------------------------------------------------------------


def _client(**gate: Any) -> Any:
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from aeon.runtime.app import create_app

    g = Gate(mode="enforce", monitor=Monitor(Budget(baseline_n=5)), **gate)
    client = TestClient(create_app(g, config=Config(), token="t"), raise_server_exceptions=False)
    client.headers.update({"authorization": "Bearer t", "content-type": "application/json"})
    return client


@pytest.mark.parametrize(
    "body",
    [
        '{"tool":"a","latency_ms":Infinity}',
        '{"tool":"a","latency_ms":1e400}',
        '{"tool":"a","latency_ms":NaN}',
        '{"tool":"a","latency_ms":1,"cost":Infinity}',
        '{"tool":"a","latency_ms":1,"tokens":' + "9" * 350 + "}",
        '{"tool":"a\\ud800","latency_ms":1}',
    ],
)
def test_a_result_that_cannot_be_counted_is_a_422(body: str) -> None:
    client = _client()
    answer = client.post("/v1/actions/result", content=body)
    assert answer.status_code == 422
    json.loads(answer.text, parse_constant=pytest.fail)  # valid JSON: no NaN token
    assert client.get("/v1/status").json()["budget"]["agents"] == {}


@pytest.mark.parametrize("value", ['"\\ud800"', "[" * 900 + "]" * 900, "NaN"])
def test_the_caller_gets_the_decision_whatever_the_arguments_hold(value: str) -> None:
    client = _client(include_args=True)
    answer = client.post("/v1/actions/evaluate", content='{"tool":"a","args":{"x":' + value + "}}")
    assert answer.status_code == 200
    seen = client.get("/v1/decisions").json()["decisions"]
    assert answer.json()["decision_id"] == seen[0]["decision_id"]
    assert answer.json()["allowed"] is True


def test_an_error_that_quotes_a_lone_surrogate_can_be_sent() -> None:
    client = _client()
    assert client.post("/v1/actions/evaluate", content='{"tool":"\\ud800"}').status_code == 422
    answer = client.post("/v1/mode", content='{"mode":"\\ud800"}')
    assert answer.status_code == 422
    assert client.get("/v1/decisions", headers={"authorization": "no"}).headers[
        "www-authenticate"
    ] == ("Bearer")


def test_a_wrong_campaign_is_a_422_and_leaves_no_job() -> None:
    client = _client()
    body = json.dumps({"campaign": {**SMALL, "blast_radius": 5}})
    assert client.post("/v1/campaigns", content=body).status_code == 422
    assert client.get("/v1/campaigns").json()["running"] == []
