# Roll out in shadow mode

A concrete sequence for putting the gate in front of a real agent without stopping anything on day one. The reasoning is in [Shadow-first adoption](../concepts/shadow-first.md).

## Day 1: shadow, audit on

```bash
aeon init                    # writes aeon.toml (mode = "shadow") and aeon_axioms.py
aeon doctor
```

Wrap the executor with `enforce` (see [plain Python](plain-python.md) or an adapter) and ship. Nothing is stopped. Every decision goes to `.aeon/audit.jsonl`. If you cannot write to local disk, use `audit = "memory"` or an `sqlite:` path, and keep in mind that "off" means no record.

## First week: read the log

```bash
aeon audit tail -n 200 --type decision
aeon audit export --format csv -o decisions.csv
aeon audit verify
```

Questions to answer from real traffic:

1. Which axioms fire, how often, on which tools?
2. For the verdicts at `BLOCK`, would stopping have been right? Count the wrong ones.
3. What does the baseline look like? `GET /v1/status` (or `aeon_status` over MCP) shows each agent's calibration progress, `deviation`, `accumulated` and level.
4. Is `audit.gap` appearing? Then your event rate exceeds the queue.

## Decide with the shadow report

Unreleased: in `main`, not on PyPI yet. The [shadow report](reports.md#shadow-report) answers the first two questions in one page: what enforce mode would have stopped, by axiom, agent, tool and boundary, with every stopped decision listed.

```bash
aeon audit shadow-report -o shadow.md                 # read it with the owner of the agent
aeon audit shadow-report --noise noise.json -o shadow.md   # after marking what was wrong
```

Go through the listed decisions and put each one that should not have been stopped in the noise file. Then decide rule by rule:

| What the report shows for a rule | What to do |
|---|---|
| It stopped nothing in a period with real traffic | Check that it can fire at all, with a [campaign](campaigns.md) or a test. A rule that never ran is not a proven rule. |
| Every stop was right | A candidate for `LIMIT`, or for `BLOCK` if nobody should ever approve that action. |
| Some stops were wrong and you see the pattern | Fix the rule, not the noise file. Go back to shadow for that rule. |
| Many stops were wrong | Leave it at `ALERT`. Enforcing it now teaches people to approve without reading. |

The report undercounts what follows a `BLOCK`: in enforce the agent would have been held in Safe State, and in shadow it went on.

## Then: promote one rule at a time

1. Set the budget's thresholds from what you saw ([How to calibrate a budget](../kb/calibrate-budget.md)). Keep it at `ALERT` first.
2. Switch the rules you trust to `LIMIT` and wire an approval path.
3. Switch to `enforce` for one agent, with one `BLOCK` rule you can explain. Keep the others in shadow. The mode is gate-wide, so use a separate gate or deployment if you need per-agent modes.
4. Rehearse the exit: `gate.reset("agent")` and the kill-switch, so the first Safe State is not the first time anyone used them.

## Rolling back

Set `mode = "shadow"` (or `AEON_MODE=shadow`, or `POST /v1/mode`). The change is recorded in the audit log as a `mode` event.

## Before you trust a verdict

Run a [campaign](campaigns.md) with a fault that matters to you, in `staging`. And read [What BLOCK guarantees](../kb/what-block-guarantees.md) and [Known limits](../known-limits.md).
