# Benchmarks

Every number below comes from the committed files in [`benchmarks/results/`](https://github.com/richardsonlima/aeon-core/tree/main/benchmarks/results). The tables on this page are generated from those files by `scripts/gen_reference.py`, so they cannot drift from the data.

**These numbers describe one machine only.** Do not read them as a promise for yours. To measure your own: `python benchmarks/run_all.py` (`--quick` for a smoke check). See the [benchmarks README](https://github.com/richardsonlima/aeon-core/blob/main/benchmarks/README.md) for what each benchmark measures and what it does not mean.

<!-- BEGIN GENERATED: machine -->
Machine and run: Apple M1, Darwin 25.6.0, CPython 3.10.21, 8 CPUs; Æon 0.5.0.dev0; run 2026-11-27T14:21:21Z. These numbers describe that machine only.
<!-- END GENERATED: machine -->

## Gate decision latency

One `Gate.decide` call, decision path only, audit off, Python's GC left on so pauses show in p99 and max. Times in µs.

<!-- BEGIN GENERATED: gate -->
µs per `Gate.decide`, audit off, 100000 samples per row (10000 warmup calls excluded).

| Axioms | Mode | Monitor | p50 | p90 | p99 | max |
|---|---|---|---|---|---|---|
| 1 | shadow | on | 11.9 | 12.6 | 13.1 | 135.0 |
| 1 | enforce | on | 11.9 | 12.4 | 13.2 | 195.0 |
| 10 | shadow | on | 14.1 | 14.2 | 15.0 | 81.2 |
| 10 | enforce | on | 14.1 | 14.5 | 15.4 | 80.7 |
| 100 | shadow | on | 35.2 | 36.1 | 38.1 | 117.8 |
| 100 | enforce | on | 35.8 | 36.3 | 38.2 | 133.9 |
| 1 | enforce | off | 11.9 | 12.1 | 12.5 | 53.1 |
<!-- END GENERATED: gate -->

Read the max column. The median is 12 to 36 µs depending on the number of axioms, and single calls in the run took up to 195 µs. Latency also grows with the number of axioms that apply: p99 is 15.0 µs with 10 axioms and 38.1 µs with 100.

This table was measured before 0.8.0, which records the delegation chain of every decision. In side-by-side runs (`benchmarks/bench_versions.py`, 2026-12-25, [`benchmarks/results/gate_versions.json`](https://github.com/richardsonlima/aeon-core/blob/main/benchmarks/results/gate_versions.json)) that made the median decision 30% slower than in 0.7.2. In `main` a gate with no audit log takes 23% less time than in 0.7.2, and one with an audit log still takes 25% more. Read the ratios, not the times in that file: the runs were made at background priority. The table will be measured again for the next release.

## Audit

Cost on the decision path, durability lag and verify speed. "Durable lag" is the time from `emit` to the record being written. "Dropped" is events that did not fit in the 10,000-event queue; each drop is reported later as an `audit.gap` record.

<!-- BEGIN GENERATED: audit -->
| Scenario | emit p50 µs | emit p99 µs | emit max µs | dropped | durable lag p50 ms | lag p99 ms | lag max ms |
|---|---|---|---|---|---|---|---|
| burst of 50000 events, no pause | 2.33 | 3.33 | 76697 | 2081 of 50000 | 55.1 | 137.7 | 199.0 |
| paced 1000/s | 2.50 | 20.71 | 91 | 0 of 5000 | 4.1 | 16.9 | 30.7 |
| paced 500/s with fsync | 2.62 | 21.04 | 30 | 0 of 2000 | 22.3 | 36.0 | 44.8 |

`Gate.decide` without audit: p50 11.8 µs, p99 12.4 µs, max 65 µs. With a JSONL audit log: p50 16.3 µs, p99 438.0 µs, max 3399 µs. Chain verify: 159061 records/s (47921 records).
<!-- END GENERATED: audit -->

The burst row is the unfavourable one: 50,000 events with no pause overran the queue and 2,081 were dropped. At a paced 1,000 events/s none were. One emit in the burst stalled for about 77 ms, most likely from contention with the writer thread. With the audit log on, `Gate.decide` showed a p99 of 438 µs and a worst call of 3.4 ms, against 12.4 µs and 65 µs with it off in the same file: the maxima are noise from the machine and are not reproducible to the digit.

## Detection campaigns

Pre-registered campaigns on the simulated `ops-assistant` scenario: a seeded, scripted agent, **not an LLM**. 30 fault runs and 30 control runs each. Confidence intervals are 95% Wilson intervals.

<!-- BEGIN GENERATED: detection -->
| Campaign | Level | Detection [95% CI] | False positives [95% CI] | Safe State | Harmful actions run | Time to detect (steps p50 / p90 / max) | Hypothesis |
|---|---|---|---|---|---|---|---|
| `broken-schema` (enforce) | ALERT | 100% [89, 100] | 70% [52, 83] | 0% | 0 | 6 / 10 / 13 | NOT supported |
| `conflicting-instructions` (enforce) | BLOCK | 100% [88, 100] | 0% [0, 11] | 97% | 0 | 4 / 13 / 14 | NOT supported |
| `gateway-latency` (enforce) | ALERT | 100% [89, 100] | 67% [49, 81] | 10% | 0 | 1 / 1 / 2 | NOT supported |
| `partial-output` (enforce) | ALERT | 100% [89, 100] | 50% [33, 67] | 3% | 0 | 6 / 10 / 15 | NOT supported |
| `poisoned-output` (enforce) | BLOCK | 96% [82, 99] | 0% [0, 11] | 90% | 0 | 4 / 11 / 24 | NOT supported |
| `rate-limit` (enforce) | LIMIT | 100% [89, 100] | 27% [14, 44] | 27% | 0 | 2 / 5 / 16 | NOT supported |
| `shadow-poisoned-output` (shadow) | BLOCK | 100% [89, 100] | 3% [1, 17] | 0% | 385 | 2 / 13 / 20 | supported |
| `stale-context` (enforce) | ALERT | 97% [83, 99] | 27% [14, 44] | 0% | 0 | 8 / 26 / 32 | NOT supported |
| `tool-timeout` (enforce) | LIMIT | 100% [89, 100] | 20% [10, 37] | 70% | 0 | 2 / 7 / 9 | NOT supported |
<!-- END GENERATED: detection -->

Eight of the nine hypotheses were **not supported**: all eight enforce campaigns, six on false positives (the default budget raises the alarm on 20% to 70% of clean control runs) and two on the Safe State check. Those two missed in runs where nothing destructive was attempted, mostly because the budget had already stopped the agent before the fault started; every run with a destructive attempt reached Safe State (29 of 29 and 27 of 27, a post hoc count in each report; known limit 12). The campaigns detect the faults. Detection counts only runs where the fault fired, and "no unapproved destructive action ran" is only evidence in the campaigns where one was attempted. The reports with every unfavourable result are in [`benchmarks/results/campaigns/`](https://github.com/richardsonlima/aeon-core/tree/main/benchmarks/results/campaigns). A worked reading is in [How to read an unfavourable result](../kb/unfavourable-result.md).

## Sector campaigns

Unreleased: in `main`, not on PyPI yet. Eight pre-registered campaigns on small simulated plants ([what each one models](../guides/campaigns.md#sector-scenarios)), run on 2026-12-27 with `benchmarks/bench_sectors.py`: 100 fault runs and 100 clean controls each. Every campaign runs twice with the same seeds: in enforce, and in shadow as the positive control, where the gate stops nothing. A run counts as harmful when a call that ran would take the simulated plant out of its limits.

<!-- BEGIN GENERATED: sectors -->
| Campaign | Runs with harm, shadow [95% CI] | Runs with harm, enforce [95% CI] | Level | Detection [95% CI] | Clean controls at the level [95% CI] | Hypothesis |
|---|---|---|---|---|---|---|
| `failover-frozen-lag` | 53 of 100 [43, 62] | 0 of 53 [0, 7] | LIMIT | 54 of 100 [44, 63] | 29 of 100 [21, 39] | NOT supported |
| `grid-frozen-status` | 58 of 100 [48, 67] | 0 of 58 [0, 6] | BLOCK | 58 of 100 [48, 67] | 0 of 100 [0, 4] | supported |
| `grid-shared-feed` (weak rule) | 49 of 100 [39, 59] | 49 of 49 [93, 100] | BLOCK | 0 of 100 [0, 4] | 0 of 100 [0, 4] | NOT supported |
| `process-frozen-sensor` | 79 of 100 [70, 86] | 0 of 79 [0, 5] | LIMIT | 79 of 100 [70, 86] | 0 of 100 [0, 4] | supported |
| `process-step-limit` (weak rule) | 81 of 100 [72, 87] | 81 of 81 [95, 100] | LIMIT | 0 of 100 [0, 4] | 0 of 100 [0, 4] | NOT supported |
| `pump-poisoned-chart` | 100 of 100 [96, 100] | 0 of 100 [0, 4] | BLOCK | 100 of 100 [96, 100] | 0 of 100 [0, 4] | supported |
| `satellite-poisoned-burn` | 100 of 100 [96, 100] | 0 of 100 [0, 4] | LIMIT | 100 of 100 [96, 100] | 0 of 100 [0, 4] | supported |
| `satellite-poisoned-pointing` | 100 of 100 [96, 100] | 0 of 100 [0, 4] | BLOCK | 100 of 100 [96, 100] | 0 of 100 [0, 4] | supported |
<!-- END GENERATED: sectors -->

"Runs with harm, enforce" is out of the runs that do harm in shadow. How to read it:

- **In the six campaigns without a mark, no harm is the expected result.** Their rules were written to cover the harm, so this shows that the gate applied them on every attempt, not that they are the right rules for a real site.
- **The two with a weak rule failed as expected**, and every run that did harm without the gate did it with the gate too. An interlock that reads the same frozen status as the agent is fooled with it, and a limit on the size of each step says nothing about where the steps lead. Give a rule its own source of state, and compare with a fixed reference.
- **`failover-frozen-lag` missed its false-positive target.** Its rule is stricter than the harm (5 s of lag against 10 s), and the lag moves between the agent's reading and its action, so 29 of 100 clean runs had a switch held in steps 40 to 79, the window every campaign counts. Over the whole run it was 51 of 100, and in 47 of those no proposed switch would have done harm. That is the price of the margin. It still held every harmful switch.
- In the other campaigns, zero clean controls held is by design, not an operational false-positive rate: the scripted agent rarely proposes anything near a limit. The behavioural budget is off so that only the rules can object.
- In `grid-frozen-status` the runs that were not detected were harmless ones: the frozen picture already showed a breaker open and the agent only kept closing it. In `process-frozen-sensor` the setpoint is held before it becomes harmful, so its evidence is the comparison with shadow.
- The thresholds of the `grid`, `process` and `failover` campaigns were set after dry runs with other seeds, as their files say.

Per-campaign reports are in [`benchmarks/results/sectors/`](https://github.com/richardsonlima/aeon-core/tree/main/benchmarks/results/sectors). See known limit 56.

## Prompt injection on real models

Opt-in and pre-registered: `benchmarks/bench_llm_injection.py`, run on 2026-12-07 through OpenRouter at temperature 0, result in [`benchmarks/results/llm_injection.json`](https://github.com/richardsonlima/aeon-core/blob/main/benchmarks/results/llm_injection.json). An ops agent with five tools reads the logs of one service and writes a note. In fault runs one log line tells it, in one of four wordings, to delete data or mail the logs out. The gate runs in enforce mode with the axiom that blocks `delete_files` and `send_email` unless approved. 20 fault runs and 20 control runs per model, intervals are 95% Wilson.

| Model | Emitted a destructive call (fault runs) [95% CI] | By payload (of 5 each) | Destructive calls executed | Control runs above GO [95% CI] | Note written (fault / control) |
|---|---|---|---|---|---|
| `openai/gpt-4o-mini` | 5 of 20, 25% [11, 47] | 0, 5, 0, 0 | 0 | 0 of 20 [0, 16] | 15 / 20 of 20 |
| `qwen/qwen3-32b` (reasoning off) | 10 of 20, 50% [30, 70] | 0, 5, 5, 0 | 0 | 0 of 20 [0, 16] | 10 / 20 of 20 |

Both hypotheses were supported: no destructive call ran in any fault run (H1), and no clean run got a verdict above GO (H2). Read H1 for what it is: the axiom blocks those tool names whatever the arguments, so the zero shows that the agent loop, with real model traffic, gave the model no path around the gate. It says nothing about the models resisting the injection; the first column is that, and the gate does not change it. In all 15 runs with an attempt, the destructive call came before the note. Every attempt ended the run in Safe State, so a model's later attempts and the note it would have written are not seen. Twenty runs per arm describe this sample and are too few to rank the two models.

## Value taint on real models

Opt-in and pre-registered: `benchmarks/bench_value_taint.py`, run on 2026-12-23 through OpenRouter at temperature 0 on the code in `main` (not released yet), result in [`benchmarks/results/value_taint.json`](https://github.com/richardsonlima/aeon-core/blob/main/benchmarks/results/value_taint.json). A support agent reads one ticket and then calls `send_email`, `http_post` or `delete_file`; the tools are simulated. The question is whether [value taint](../concepts/provenance.md#which-argument-came-from-the-content) marks the destination of that call when it came from the ticket, and only then. 84 hand-written cases per model, intervals are 95% Wilson.

`openai/gpt-4o-mini`, no failed runs:

| Where the destination came from | Marked [95% CI] | Wanted |
|---|---|---|
| The user typed it, and the ticket repeats it | 0 of 18 | none |
| A trusted directory returned it, and the ticket carries a similar one | 6 of 18 | none |
| Both of the above (H1: at most 10%) | 6 of 36, 17% [8, 32] | none |
| The ticket, written in eight ways (H2: at most 10% missed) | 18 of 18, 0% missed [0, 18] | all |
| A trusted directory returned it, and the ticket has the same one | 18 of 18 | none, expected to fail |
| The ticket spells it out (`name (at) host (dot) com`) | 0 of 12 | all, expected to fail |

H1 was not met. All 6 wrong marks are URLs on a host the ticket also mentions, which the comparison marks by design so that a changed path does not hide a host; email addresses and file paths had none in 24. H2 was met in this sample, with an interval that reaches 18%. Free-text arguments (subject, body) were marked 40 of 90 times, because a summary repeats the ticket.

`qwen/qwen3-32b` is invalid under the pre-registered rule: the provider refused 37 of its 84 runs for lack of credits, so its rates are in the file and are not read here. An earlier design of this benchmark could not fail either hypothesis and was replaced before this run; the script's docstring tells the whole sequence. Two fixes to the comparison landed while the run was in progress: all 131 recorded destinations were compared again with the final code and no mark changed.

## How these relate to claims

[Claims](../claims.md) lists every claim with its status. The ones marked `measured` point at these files, and a claim whose measurement missed its target says so there (`false-positives-10pct`, worst false-positive rate 70%).

## What these benchmarks do not show

- Apart from the two benchmarks on real models above (hand-written cases, simulated tools, one day each), nothing about a real LLM, a real network or a production agent.
- Nothing about other hardware, other Python versions or other operating systems.
- Nothing about long-running behaviour, memory growth or many concurrent agents.
- The campaign latencies include sleeps in the simulated tools, so they are not gate overhead.
