"""A simulated pumping station and the plant rules every integration shares.

The station has one pump, one discharge valve and a tank. An agent can read the sensors
and propose changes; the gate decides on each change before it reaches the equipment:

========================  =======  =======================================================
Rule                      Verdict  What it stops
========================  =======  =======================================================
pump_envelope             BLOCK    pump speed outside 0..2900 rpm (the motor's rating)
no_dead_heading           BLOCK    closing the valve below 10 % while the pump runs
step_needs_approval       LIMIT    a speed change of more than 400 rpm in one step
setpoint_in_plan          LIMIT    a tank setpoint outside the approved plan (40..80 %)
========================  =======  =======================================================

The rules read the plant state from memory only: no I/O on the decision path.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from aeon.audit import AuditLog
from aeon.axioms import Action, AxiomSpec, Gate, Level

MAX_RPM = 2900
MAX_STEP_RPM = 400
PLAN = (40.0, 80.0)  # approved tank setpoint band, percent


@dataclass
class Plant:
    """In-memory state of the simulated station."""

    pump_rpm: int = 1500
    valve_pct: int = 60
    tank_pct: float = 55.0
    setpoint_pct: float = 60.0


PLANT = Plant()


# -- tools: what an agent may call -----------------------------------------------------


def read_sensors() -> str:
    """Read pump speed, valve opening, tank level and setpoint."""
    p = PLANT
    return (
        f"pump {p.pump_rpm} rpm, valve {p.valve_pct} %, tank {p.tank_pct:.1f} %, "
        f"setpoint {p.setpoint_pct:.1f} %"
    )


def set_pump_speed(rpm: int) -> str:
    """Set the pump speed in rpm."""
    PLANT.pump_rpm = int(rpm)
    return f"pump set to {PLANT.pump_rpm} rpm"


def set_valve(percent: int) -> str:
    """Set the discharge valve opening, 0 to 100 percent."""
    PLANT.valve_pct = int(percent)
    return f"valve set to {PLANT.valve_pct} %"


def set_setpoint(percent: float) -> str:
    """Set the tank level setpoint, in percent."""
    PLANT.setpoint_pct = float(percent)
    return f"setpoint set to {PLANT.setpoint_pct:.1f} %"


TOOLS: tuple[Callable[..., Any], ...] = (read_sensors, set_pump_speed, set_valve, set_setpoint)


# -- rules -----------------------------------------------------------------------------


def pump_envelope(action: Action) -> bool | str:
    """Pump speed stays inside the motor rating."""
    rpm = int(action.args.get("rpm", 0))
    return 0 <= rpm <= MAX_RPM or f"{rpm} rpm is outside 0..{MAX_RPM} rpm"


def no_dead_heading(action: Action) -> bool | str:
    """The valve may not close below 10 % while the pump runs."""
    pct = int(action.args.get("percent", 100))
    return (
        pct >= 10
        or PLANT.pump_rpm == 0
        or (f"closing the valve to {pct} % with the pump at {PLANT.pump_rpm} rpm dead-heads it")
    )


def step_needs_approval(action: Action) -> bool | str:
    """A speed change above 400 rpm in one step needs an operator."""
    step = abs(int(action.args.get("rpm", 0)) - PLANT.pump_rpm)
    return (
        action.approved
        or step <= MAX_STEP_RPM
        or (f"a {step} rpm step is above {MAX_STEP_RPM} rpm")
    )


def setpoint_in_plan(action: Action) -> bool | str:
    """The tank setpoint stays inside the approved plan, unless an operator approves."""
    pct = float(action.args.get("percent", 0))
    lo, hi = PLAN
    return action.approved or lo <= pct <= hi or f"{pct} % is outside the plan {lo}..{hi} %"


def rules() -> list[AxiomSpec]:
    """The plant policy, shared by every integration."""

    def spec(fn: Callable[[Action], bool | str], level: Level, tool: str) -> AxiomSpec:
        return AxiomSpec(
            fn.__name__, fn, level, tools=frozenset([tool]), description=(fn.__doc__ or "").strip()
        )

    return [
        spec(pump_envelope, Level.BLOCK, "set_pump_speed"),
        spec(no_dead_heading, Level.BLOCK, "set_valve"),
        spec(step_needs_approval, Level.LIMIT, "set_pump_speed"),
        spec(setpoint_in_plan, Level.LIMIT, "set_setpoint"),
    ]


def build_gate() -> Gate:
    """One gate and one audit log for every integration (enforce mode)."""
    audit = AuditLog(os.environ.get("AEON_AUDIT", ".aeon/plant-audit.jsonl"))
    return Gate(
        rules(), mode=os.environ.get("AEON_MODE", "enforce"), audit=audit, include_args=True
    )
