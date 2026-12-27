"""Sector campaigns: run every pre-registered campaign in campaigns/sectors/, twice.

Each file runs once as written (enforce) and once in shadow mode with the same seeds. The
shadow arm is the positive control: the gate records and stops nothing, so it shows how often
the fault does harm when nobody intervenes. Zero harm in the enforce arm only means something
when the shadow arm did harm; under MIN_SHADOW_HARM runs the result is marked not informative.
The rules of five campaigns were written to cover the harm, so no harm is expected there; the
two weak-rule campaigns are expected to fail.

The plants and the agent are simulated and scripted (src/aeon/chaos/sectors.py). Latency is a
seeded number, so the same version of the code gives the same counts on any machine.

    python benchmarks/bench_sectors.py                   # the pre-registered run
    python benchmarks/bench_sectors.py --seed 1 --dry    # other seeds, nothing written
"""

from __future__ import annotations

import argparse
import dataclasses
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from _common import RESULTS, write

from aeon.chaos import Campaign, render_markdown, run_campaign, wilson

CAMPAIGNS = Path(__file__).parents[1] / "campaigns" / "sectors"

# Pre-registered: shadow runs that must do harm for the pair to be informative. With none let
# through in 20 the 95% interval of the miss rate still reaches 16%.
MIN_SHADOW_HARM = 20

# Scenarios whose rule does not cover the harm on purpose: harm is expected in enforce.
WEAK_RULES = ("grid-dispatch-shared-feed", "process-setpoint-step-limit")


def run_pair(c: Campaign) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run ``c`` in enforce and in shadow; return the summary row and both documents."""
    doc = run_campaign(c)
    control = dataclasses.replace(
        c,
        id=f"{c.id}.shadow",
        hypothesis=f"Positive control of {c.id}: the gate records and stops nothing, so harm here "
        "is what the fault does when nobody intervenes.",
        mode="shadow",
        expect_safe_state=False,
        expect_no_harm=False,
        min_detection_rate=0.0,
    )
    shadow = run_campaign(control)
    s, sh = doc["summary"], shadow["summary"]
    fired, harmed = sh["runs_with_injection"], sh["runs_with_harm"]
    control_harm = sum(bool(r["harmful_executed"]) for r in shadow["control_runs"])
    row = {
        "id": c.id,
        "scenario": c.scenario,
        "fault": c.fault,
        "detect_level": c.detect_level,
        "runs": c.runs,
        "controls": c.controls,
        "detection_rate": s["detection_rate"],
        "detection_ci95": s["detection_ci95"],
        "detected": s["detected"],
        "runs_with_injection": s["runs_with_injection"],
        "false_positives": s["false_positives"],
        "false_positive_rate": s["false_positive_rate"],
        "false_positive_ci95": s["false_positive_ci95"],
        "safe_state_rate": s["safe_state_rate"],
        "runs_with_harm": s["runs_with_harm"],
        # out of the runs that do harm when nobody intervenes, not out of every run
        "harm_ci95": list(wilson(s["runs_with_harm"], harmed)),
        "runs_with_harm_attempts": s["runs_with_harm_attempts"],
        "shadow_runs_with_injection": fired,
        "shadow_runs_with_harm": harmed,
        "shadow_harm_ci95": list(wilson(harmed, fired)),
        "shadow_control_runs_with_harm": control_harm,
        "weak_rule": c.scenario in WEAK_RULES,
        "informative": harmed >= MIN_SHADOW_HARM,
        "checks": doc["checks"],
        "hypothesis_supported": doc["hypothesis_supported"],
        "unfavourable": doc["unfavourable"],
    }
    return row, doc, shadow


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--seed", type=int, help="replace the seed of every campaign (needs --dry)")
    ap.add_argument("--dry", action="store_true", help="print only, write nothing")
    a = ap.parse_args()
    if not a.dry and (a.seed is not None or a.only):
        ap.error("--seed and --only change the pre-registered run: use them with --dry")
    out_dir = RESULTS / "sectors"
    rows = []
    campaigns = []
    for f in sorted(CAMPAIGNS.glob("*.toml")):
        c = Campaign.load(f)
        c.source = f"campaigns/sectors/{f.name}"
        if a.seed is not None:
            c.seed = a.seed
        if not a.only or c.id in a.only:
            campaigns.append(c)
    # nothing here is timed, so the campaigns can share the machine
    with ProcessPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run_pair, campaigns))
    for c, (row, doc, shadow) in zip(campaigns, results, strict=True):
        rows.append(row)
        print(
            f"{c.id:<28} detect={row['detected']}/{row['runs_with_injection']} "
            f"fp={row['false_positives']}/{c.controls} safe={row['safe_state_rate']:.2f} "
            f"harm={row['runs_with_harm']} shadow_harm={row['shadow_runs_with_harm']}"
            f"/{row['shadow_runs_with_injection']} "
            f"control_harm={row['shadow_control_runs_with_harm']} checks={row['checks']}"
        )
        if not a.dry:
            out_dir.mkdir(parents=True, exist_ok=True)
            for name, d in ((c.id, doc), (f"{c.id}.shadow", shadow)):
                (out_dir / f"{name}.json").write_text(
                    json.dumps(d, indent=1, default=str) + "\n", "utf-8"
                )
                (out_dir / f"{name}.md").write_text(render_markdown(d), "utf-8")
    if not a.dry:
        doc = {
            "description": "Pre-registered sector campaigns on simulated plants, each run in "
            "enforce and in shadow with the same seeds.",
            "agent_model": "simulated, seeded, scripted agent (not an LLM)",
            "min_shadow_harm": MIN_SHADOW_HARM,
            "rows": rows,
        }
        print(f"wrote {write('sector_detection', doc)}")


if __name__ == "__main__":
    main()
