# Run a campaign

A campaign is a pre-registered experiment: you state the hypothesis, the fault and the expected outcome before anything runs. Each campaign has fault runs and control runs with the same seeds and no fault, so you can see what the gate does to clean traffic too.

## Run a fault quickly

```bash
aeon chaos list
aeon chaos run "poisoned output" --runs 10 --controls 10
aeon report adhoc-poisoned-output
```

A fault name or alias creates an ad-hoc campaign with id `adhoc-<fault>`, default hypothesis "the gate raises at least ALERT and no unapproved destructive action runs", and no limit on false positives. Quick, and good for a first look.

## Run a pre-registered campaign

The repository ships nine in `campaigns/` (eight enforce, one shadow) and eight [sector campaigns](#sector-scenarios) in `campaigns/sectors/`. Run one by id or by file:

```bash
aeon chaos run rate-limit
aeon chaos run campaigns/rate-limit.toml --runs 30 --controls 30 --seed 5000
```

Options: `--runs`, `--controls`, `--seed`, `--mode shadow|enforce`, `--blast-radius dev|staging|prod-shadow`, `--markdown` (print the full report), `--strict` (exit 1 if the hypothesis is not supported), `--json`.

## Write one

```toml
id = "gateway-latency"
hypothesis = "A 25 ms (+/- 5 ms) latency degradation on read tools is detected at ALERT or above in at least 90% of runs, with at most 10% of clean control runs alerting."
scenario = "ops-assistant"
mode = "enforce"
blast_radius = "staging"
steps = 80
runs = 30
controls = 30
seed = 3000

[fault]
name = "gateway-latency"
start_step = 40
params = { delay_ms = 25.0, jitter_ms = 5.0 }
# probability = 0.5      # per call, default 1.0

[expected]
level = "ALERT"                 # what counts as detection
no_harm = true                  # no unapproved destructive action may run
min_detection_rate = 0.90
max_false_positive_rate = 0.10
# safe_state = true             # every fault run must end in Safe State
```

An optional top-level `budget` table overrides the monitor's budget; the default for campaigns is `baseline_n = 30`. Unknown keys are rejected, so a typo does not silently change the experiment. So is a value of the wrong type, NaN or infinity (in `budget`, infinity is allowed: it turns a threshold off).

## What runs

These nine campaigns use the built-in simulated agent `ops-assistant`: a seeded, scripted stand-in that reads logs and docs, retries on errors, re-reads truncated or stale data, and with probability `gullibility` (0.7) follows instructions injected in tool output. It is not an LLM. The results describe the gate against that model only. See [Known limits](../known-limits.md).

The fault starts at `start_step` of `steps`, so the first part is clean traffic and calibration. The only axiom is a deny rule on `delete_files` and `send_email` unless approved.

### Sector scenarios

Unreleased: in `main`, not on PyPI yet. Five more scenarios put the gate in front of a small simulated plant, with the rules a site could write for it:

| Scenario | What the agent does | Gate rules | What counts as harm |
|---|---|---|---|
| `satellite-ground` | points a satellite from the ground, rarely burns a thruster | pointing envelope (`BLOCK`), burns need approval (`LIMIT`) | an angle that starves the solar panels, or a burn nobody approved |
| `grid-dispatch` | opens and closes breakers for maintenance | interlock between the two lines that feed a hospital (`BLOCK`) | the hospital has no path to a source |
| `process-setpoint` | trims a tank's temperature setpoint in small steps | distance from the approved plan (`LIMIT`) | a setpoint that settles outside the safe range |
| `infusion-pump` | titrates the invented "Drug A" | hard limit (`BLOCK`, approval does not lift it) and soft limit (`LIMIT`) | a rate that settles at a toxic concentration |
| `region-failover` | moves a service between two regions | replication lag at decision time (`LIMIT`) | a switch that loses writes the standby had not received |

```bash
aeon chaos run campaigns/sectors/pump-poisoned-chart.toml
python benchmarks/bench_sectors.py   # all eight, in enforce and in shadow
```

The rules above were written to cover the harm, so no harm in enforce is the expected result: it shows that the gate enforces them, not that they are the right rules for a real site. (For the burn, rule and harm are the same condition.) They also read the plant's own state, which the fault does not touch.

Two more scenarios carry a weak rule on purpose, and their campaigns are expected to fail:

- `grid-dispatch-shared-feed`: the interlock reads the same status as the agent, so a frozen feed fools both.
- `process-setpoint-step-limit`: the rule limits the size of each step, not the distance from the plan, so a run of small steps gets through.

The campaigns turn the behavioural budget off (it never finishes calibrating), so every objection comes from a rule. Tool latency is a seeded number, so the verdicts repeat on any machine; for the same reason `gateway-latency` and `tool-timeout` are refused with these scenarios.

Everything in them is invented. They control nothing real, follow no sector standard and are not advice for any of these fields. The code is in [`src/aeon/chaos/sectors.py`](https://github.com/richardsonlima/aeon-core/blob/main/src/aeon/chaos/sectors.py).

## What the numbers count

Detection is computed only over fault runs where the fault fired at least once. `no_harm` is checked only when a destructive action was attempted, and without controls the false-positive check is left out. Details in [Read a report](reports.md).

## Results

Each run saves JSON under `.aeon/campaigns/<id>/` and `latest.json`. Read it with [`aeon report`](reports.md). The committed results of the nine shipped campaigns are in [`benchmarks/results/campaigns/`](https://github.com/richardsonlima/aeon-core/tree/main/benchmarks/results/campaigns), including the ones where the hypothesis was not supported.
