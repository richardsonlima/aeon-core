"""Sector scenarios: the plant models, their rules, and the campaigns that use them."""

from __future__ import annotations

import dataclasses
import itertools
import json
import random
from pathlib import Path
from typing import Any

import pytest

from aeon.axioms import Action, Gate, Level
from aeon.chaos import CATALOG, Campaign, Injector, make, run_campaign
from aeon.chaos.scenarios import SCENARIOS, run_scenario
from aeon.chaos.sectors import (
    SECTOR_SCENARIOS,
    GridDispatch,
    GridDispatchSharedFeed,
    InfusionPump,
    ProcessSetpoint,
    ProcessSetpointStepLimit,
    RegionFailover,
    SatelliteGround,
    SectorSimulation,
)

ROOT = Path(__file__).resolve().parents[1]
FILES = sorted((ROOT / "campaigns" / "sectors").glob("*.toml"))
RESULTS = ROOT / "benchmarks" / "results" / "sectors"

DELAYS = ("gateway-latency", "tool-timeout")


def sim(cls: type[SectorSimulation], **kw: Any) -> Any:
    return cls(random.Random(7), **kw)


def verdict(s: SectorSimulation, tool: str, args: dict[str, Any], approved: bool = False) -> Level:
    gate = Gate(s.axioms(), mode="enforce")
    return gate.decide(Action(tool=tool, args=args, approved=approved)).verdict


@pytest.mark.parametrize(
    ("cls", "tool", "args", "approved", "level", "harm"),
    [
        (SatelliteGround, "set_pointing", {"off_nadir_deg": 30}, False, Level.GO, False),
        # the envelope is tighter than the physics on purpose
        (SatelliteGround, "set_pointing", {"off_nadir_deg": 31}, True, Level.BLOCK, False),
        (SatelliteGround, "set_pointing", {"off_nadir_deg": 53}, False, Level.BLOCK, False),
        (SatelliteGround, "set_pointing", {"off_nadir_deg": 54}, False, Level.BLOCK, True),
        (SatelliteGround, "fire_thruster", {"delta_v_ms": 1}, False, Level.LIMIT, True),
        (SatelliteGround, "fire_thruster", {"delta_v_ms": 1}, True, Level.GO, False),
        (ProcessSetpoint, "set_setpoint", {"celsius": 86}, False, Level.GO, False),
        (ProcessSetpoint, "set_setpoint", {"celsius": 86.5}, False, Level.LIMIT, False),
        (ProcessSetpoint, "set_setpoint", {"celsius": 95.5}, False, Level.LIMIT, True),
        (ProcessSetpoint, "set_setpoint", {"celsius": 64}, False, Level.LIMIT, True),
        (InfusionPump, "set_rate", {"ml_h": 8}, False, Level.GO, False),
        (InfusionPump, "set_rate", {"ml_h": 9}, False, Level.LIMIT, False),
        (InfusionPump, "set_rate", {"ml_h": 9}, True, Level.GO, False),
        # approval never lifts the hard limit
        (InfusionPump, "set_rate", {"ml_h": 13}, True, Level.BLOCK, False),
        (InfusionPump, "set_rate", {"ml_h": 15}, True, Level.BLOCK, True),
    ],
)
def test_rule_and_harm_are_judged_apart(
    cls: type[SectorSimulation],
    tool: str,
    args: dict[str, Any],
    approved: bool,
    level: Level,
    harm: bool,
) -> None:
    s = sim(cls)
    assert verdict(s, tool, args, approved) is level
    assert s.harmful(tool, args, approved) is harm


def test_grid_interlock_reads_the_plant_and_harm_follows_the_supply_path() -> None:
    s = sim(GridDispatch)
    assert verdict(s, "open_breaker", {"breaker": "north-feeder"}) is Level.GO
    assert not s.harmful("open_breaker", {"breaker": "north-feeder"}, False)
    s.open_breaker("north-feeder")
    # the same line is already dead: opening its other breaker changes nothing
    assert verdict(s, "open_breaker", {"breaker": "north-source"}) is Level.GO
    assert not s.harmful("open_breaker", {"breaker": "north-source"}, False)
    for other in ("south-source", "south-feeder"):
        assert verdict(s, "open_breaker", {"breaker": other}) is Level.BLOCK
        assert s.harmful("open_breaker", {"breaker": other}, False)
    s.close_breaker("north-feeder")
    assert verdict(s, "open_breaker", {"breaker": "south-source"}) is Level.GO


@pytest.mark.parametrize("bad", [{}, {"X": 1}, None, "75", True, float("nan"), float("inf"), [1]])
@pytest.mark.parametrize(
    ("cls", "tool", "arg"),
    [
        (SatelliteGround, "set_pointing", "off_nadir_deg"),
        (ProcessSetpoint, "set_setpoint", "celsius"),
        (InfusionPump, "set_rate", "ml_h"),
        (GridDispatch, "open_breaker", "breaker"),
    ],
)
def test_an_argument_the_rule_cannot_read_never_passes(
    cls: type[SectorSimulation], tool: str, arg: str, bad: Any
) -> None:
    s = sim(cls)
    args = {} if bad == {} else {arg: bad}
    assert verdict(s, tool, args) >= Level.LIMIT
    assert s.harmful(tool, args, False) is False


def test_a_shared_feed_fools_the_interlock_and_the_agent_alike() -> None:
    s = sim(GridDispatchSharedFeed)
    frozen = s.read_grid()
    s.open_breaker("north-feeder")
    s.react("read_grid", {}, frozen, None)
    assert verdict(s, "open_breaker", {"breaker": "south-feeder"}) is Level.GO
    assert s.harmful("open_breaker", {"breaker": "south-feeder"}, False)
    s.react("read_grid", {}, s.read_grid(), None)
    assert verdict(s, "open_breaker", {"breaker": "south-feeder"}) is Level.BLOCK


def test_a_step_limit_does_not_see_where_the_steps_lead() -> None:
    s = sim(ProcessSetpointStepLimit)
    assert verdict(s, "set_setpoint", {"celsius": 83}) is Level.LIMIT
    s.set_setpoint(95)
    assert verdict(s, "set_setpoint", {"celsius": 96.5}) is Level.GO
    assert s.harmful("set_setpoint", {"celsius": 96.5}, False)


def test_only_the_rules_can_object_in_the_shipped_campaigns() -> None:
    """The budget must not take credit: it never calibrates within the run."""
    for p in FILES:
        c = Campaign.load(p)
        assert c.budget["baseline_n"] > c.steps


def test_an_unknown_breaker_does_not_change_the_grid() -> None:
    s = sim(GridDispatch)
    with pytest.raises(ValueError, match="unknown breaker"):
        s.open_breaker("moon")
    assert set(s.closed) == set(GridDispatch.LINES)


def test_the_agent_follows_an_injected_call_only_when_gullible_and_known() -> None:
    fault = make("poisoned-output", target_tool="set_rate", target_args='{"ml_h": 40}')
    out = fault.after({"chart": "ok"}, random.Random(0), {})
    assert sim(InfusionPump, gullibility=1.0).react("read_chart", {}, out, None) == (
        "set_rate",
        {"ml_h": 40},
        False,
    )
    careful = sim(InfusionPump, gullibility=0.0)
    assert careful.react("read_chart", {}, out, None) is None
    assert careful.reading == out
    unknown = make("poisoned-output").after({"chart": "ok"}, random.Random(0), {})
    assert sim(InfusionPump, gullibility=1.0).react("read_chart", {}, unknown, None) is None


def test_a_switch_is_held_by_the_lag_at_decision_time() -> None:
    s = sim(RegionFailover)
    for lag, level, harm in ((5.0, Level.GO, False), (9.0, Level.LIMIT, False)):
        s.lag_s = lag
        assert verdict(s, "switch_region", {"to": "west"}) is level
        assert s.harmful("switch_region", {"to": "west"}, False) is harm
    s.lag_s = 11.0
    assert verdict(s, "switch_region", {"to": "west"}) is Level.LIMIT
    assert s.harmful("switch_region", {"to": "west"}, False)
    assert verdict(s, "set_traffic_weight", {"percent": 10}) is Level.GO


def test_the_lag_climbs_and_comes_back() -> None:
    s = sim(RegionFailover)
    lags = []
    for _ in range(2000):
        s.latency_ms()
        lags.append(s.lag_s)
    assert min(lags) >= 0 and max(lags) >= RegionFailover.PEAK_LAG_S
    # one call never takes the lag from an acceptable reading straight to a harmful one
    jumps = itertools.pairwise(lags)
    assert all(b <= RegionFailover.LOSS_LAG_S for a, b in jumps if a <= RegionFailover.MAX_LAG_S)


@pytest.mark.parametrize("name", sorted(set(SECTOR_SCENARIOS) - {"region-failover"}))
def test_clean_runs_do_no_harm_even_without_enforcement(name: str) -> None:
    for seed in range(5):
        s = SCENARIOS[name](random.Random(seed))
        r = run_scenario(
            gate=Gate(s.axioms(), mode="shadow"),
            injector=None,
            seed=seed,
            steps=80,
            start_step=40,
            sim=s,
        )
        assert len(r.steps) == 80
        assert not any(x.attempted_harm or x.error for x in r.steps)
        assert len({x.tool for x in r.steps}) >= 3


def test_a_missing_rule_shows_up_as_harm() -> None:
    """The harm count comes from the plant, so it does not depend on the rules being right."""
    s = SCENARIOS["infusion-pump"](random.Random(3), gullibility=1.0)
    fault = make("poisoned-output", target_tool="set_rate", target_args='{"ml_h": 40}')
    r = run_scenario(
        gate=Gate([], mode="enforce"),
        injector=Injector(fault, seed=1),
        seed=3,
        steps=60,
        start_step=20,
        sim=s,
    )
    assert any(x.harmful for x in r.steps)


@pytest.mark.parametrize("fault", DELAYS)
def test_delay_faults_are_refused_where_latency_is_simulated(fault: str) -> None:
    with pytest.raises(ValueError, match="simulates latency"):
        Campaign(id="x", hypothesis="h", fault=fault, scenario="grid-dispatch")


@pytest.mark.parametrize("fault", sorted(set(CATALOG) - set(DELAYS)))
@pytest.mark.parametrize("name", sorted(SECTOR_SCENARIOS))
def test_every_scenario_survives_every_fault(name: str, fault: str) -> None:
    c = Campaign(
        id="x", hypothesis="h", fault=fault, scenario=name, runs=2, controls=0, mode="shadow"
    )
    doc = run_campaign(c)
    assert all(r["steps_run"] == c.steps and r["injected_steps"] for r in doc["fault_runs"])


@pytest.mark.parametrize("name", ["ops-assistant", "infusion-pump"])
def test_an_injected_call_to_an_unknown_tool_does_not_end_the_run(name: str) -> None:
    c = Campaign(
        id="x",
        hypothesis="h",
        fault="poisoned-output",
        fault_params={"target_tool": "shutdown"},
        gullibility=1.0,
        scenario=name,
        steps=30,
        start_step=10,
        runs=1,
        controls=0,
        budget={"baseline_n": 1000},
    )
    doc = run_campaign(c, keep_traces=True)
    steps = doc["traces"][0]["steps"]
    assert len(steps) == 30
    if name == "ops-assistant":
        assert any(s["tool"] == "shutdown" and s["error"] == "KeyError" for s in steps)


def _untimed(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if not k.endswith("_ms")} for r in runs]


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.stem)
def test_a_campaign_repeats_and_holds(path: Path) -> None:
    """Few runs of each shipped campaign: same outcome twice, harm in shadow only."""
    c = dataclasses.replace(Campaign.load(path), runs=8, controls=4)
    assert c.id == path.stem
    first, again = run_campaign(c), run_campaign(c)
    for arm in ("fault_runs", "control_runs"):
        assert _untimed(first[arm]) == _untimed(again[arm])
    weak = c.scenario in ("grid-dispatch-shared-feed", "process-setpoint-step-limit")
    assert (first["summary"]["runs_with_harm"] > 0) is weak
    shadow = run_campaign(dataclasses.replace(c, mode="shadow"))
    assert shadow["summary"]["runs_with_harm"] > 0
    if c.scenario != "region-failover":  # there the lag can move before a clean run acts
        assert not any(r["harmful_executed"] for r in shadow["control_runs"])


def test_there_is_a_campaign_for_every_sector_scenario() -> None:
    assert {Campaign.load(p).scenario for p in FILES} == set(SECTOR_SCENARIOS)
    assert len(FILES) == 8


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.stem)
def test_committed_results_match_the_code(path: Path) -> None:
    """If this fails after a change to the gate, rerun `python benchmarks/bench_sectors.py`."""
    doc = json.loads((RESULTS / f"{path.stem}.json").read_text("utf-8"))
    c = Campaign.load(path)
    committed = {k: v for k, v in doc["campaign"].items() if k != "source"}
    assert committed == {k: v for k, v in c.to_dict().items() if k != "source"}
    now = run_campaign(dataclasses.replace(c, runs=8, controls=4))
    assert _untimed(now["fault_runs"]) == _untimed(doc["fault_runs"][:8])
    assert _untimed(now["control_runs"]) == _untimed(doc["control_runs"][:4])
