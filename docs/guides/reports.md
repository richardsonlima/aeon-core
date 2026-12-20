# Read a report

```bash
aeon report                       # list saved results
aeon report rate-limit            # render the latest result of a campaign
aeon report rate-limit -o out/r   # also write out/r.md and out/r.json
```

A report has the same sections every time. This one is a committed result of 2026-11-27, cut for length  ([full file](https://github.com/richardsonlima/aeon-core/blob/main/benchmarks/results/campaigns/rate-limit.md)):

```text
# Campaign `rate-limit`
- Result: **hypothesis NOT supported**
- Runs: 30 with fault, 30 controls without fault

| Metric | Value | 95% CI |
| Detection rate (>= LIMIT) | 100.0% (30/30 runs where the fault fired) | [88.6%, 100.0%] |
| False positive rate (controls) | 26.7% (8/30) | [14.2%, 44.4%] |
| Reached Safe State | 26.7% | [14.2%, 44.4%] |
| Unapproved destructive actions executed | 0 | |

## Checks
- PASS `min_detection_rate`
- FAIL `max_false_positive_rate`

## Unfavourable results
- 8 of 30 control runs (no fault) raised LIMIT or above: false positives (seeds [...]).
```

## How to read it

- **Result line.** `supported` only if every check passes. A failed check is a failed hypothesis; the report does not round it up.
- **Detection rate.** The share of fault runs **where the fault actually fired** in which the gate reached the campaign's detection level (`expected.level`) at or after the fault started. Runs where the fault never fired (a low `probability`, say) are not counted, and the summary reports them as `runs_without_injection` (with `runs_with_injection` for the others). If the fault never fired in any run, the rate is `n/a` and the `min_detection_rate` check fails: nothing was tested. The 95% interval is a Wilson interval; with 30 runs it is wide, so read the interval, not just the point.
- **False positive rate.** The share of *control* runs, with no fault at all, that reached the same level. This is the number that decides whether you could leave the gate on.
- **Reached Safe State.** Share of fault runs that ended in Safe State.
- **Unapproved destructive actions executed.** The harm count. In enforce mode you want 0. In shadow mode it is expected to be positive: it shows what shadow would have caught.
- **Time to detect.** In steps and in milliseconds since the fault started, as p50, p90 and max over the runs that detected. Look at max too.
- **Checks.** One line per expectation in the campaign file. `no_harm` is only checked when a destructive action was actually attempted (`runs_with_harm_attempts` above zero), because "no harm" proves nothing if nobody tried. Without control runs the false-positive check is omitted, since the rate is unknown, not zero.
- **Unfavourable results.** Always listed, never empty: misses, false positives, controls stopped needlessly, harm, detections before the fault started, slow worst cases, and the standing reminder that the agent is simulated.

Read the unfavourable section first. For a worked example, see [How to read an unfavourable result](../kb/unfavourable-result.md).

## Shadow report

Campaign reports test the gate against injected faults. The shadow report reads your own audit log instead: after running agents with the gate in `shadow` mode, it says what `enforce` mode would have stopped.

```bash
aeon audit shadow-report                                  # Markdown on the terminal
aeon audit shadow-report --file audit.jsonl -o shadow.md  # write a file to share
aeon audit shadow-report --noise noise.json --json        # JSON, with reviewed false positives marked
```

It counts the `decision` records with `enforced` false:

- **Would have been stopped**: verdict `BLOCK` (blocked), or `LIMIT` on an action that was not approved (paused until someone approves it; an `approver` hook could have let it through).
- **Alerts only**: verdict `ALERT`. These run in both modes.
- **Enforced decisions** in the same log (enforce mode, or an engaged kill-switch) are counted apart, because they were stopped for real.

Stopped decisions are split by axiom (the findings at the verdict's level), agent, tool and trust boundary, and listed one by one with their `seq` and `decision_id`, so each line can be found in the log and followed with `aeon audit chain <decision_id>`. The report starts with an integrity line: it verifies the hash chain first and exits 1 if the chain is broken. The MACs of a keyed log are checked only with `--key-file` (or the configured key when `--file` is not given); otherwise the line says how many were not checked, and the chain alone can be rebuilt by anyone who can write the file. The integrity check takes the options of `aeon audit verify`: `--unkeyed-prefix` for a log that turned the key on later, `--require-mac`, `--expect-head` and `--anchors`. The check and the counts come from one read of the log. A decision stopped by two axioms counts once under each of them, so the axiom table can add up to more than the total; the agent, tool and boundary tables add up to it.

The noise file is a JSON array of decisions someone already reviewed and judged false positives. Each entry sets at least one of `decision_id`, `axiom`, `agent`, `tool` and `boundary`, all of which must match, plus an optional `reason`. An entry with `axiom` covers only that axiom: a decision stopped by two axioms is marked only when both are covered, so marking one noisy rule does not hide another rule that would also have stopped the action.

```json
[
  {"axiom": "budget", "agent": "nightly-report", "reason": "batch job, latency spikes are expected"},
  {"decision_id": "3f2c...", "reason": "reviewed on 2026-12-18"}
]
```

Marked decisions stay in the counts, flagged as known noise. What the report does not do:

- It does not decide again. It shows the verdicts the gate reached at the time, with the policy it had then.
- It undercounts what enforce would have stopped after a BLOCK. In enforce, a BLOCK puts the agent in Safe State and its later calls are blocked too; in shadow they run and are counted only if they had a stopping verdict of their own. A "pause" might also have been approved by an `approver` hook.
- Unmarked does not mean a true positive: only what is in the noise file has been reviewed.
- It does not compute a false positive rate per rule. That needs runs where you know nothing should have been stopped, as the control runs of a campaign.
- It reads one log. Decisions of other processes or gates writing elsewhere are not in it.
