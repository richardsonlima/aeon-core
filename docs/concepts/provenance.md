# Provenance

!!! warning "Unreleased"
    Unreleased: in `main`, not on PyPI yet.

The gate does not control what the model reads. A tool of a third-party MCP server can return text that tells the model to do something the user never asked for. Provenance makes that visible to the gate: once untrusted content has entered a run, every later action of that run is decided knowing it.

This is context taint. It marks the run, not an argument: after an untrusted result, `send_email` is marked whether or not its arguments came from that result. It over-approximates on purpose, and it is deterministic and testable.

## Turn it on

```python
from aeon.agents import Agent
from aeon.axioms import Gate
from aeon.axioms.builtin import provenance_guard
from aeon.mcp import GatedMcp

gate = Gate(mode="enforce")
gate.axioms.add(provenance_guard(["send_email", "http_post"]))  # the sensitive tools

tickets = GatedMcp(session, server="tickets", gate=gate)  # trust="untrusted" by default
await tickets.refresh()

agent = Agent(
    "openrouter:openai/gpt-4o-mini",
    tools=[*tickets.tools(), send_email],
    gate=gate,
    provenance=True,  # one ledger per run
)
run = agent.run("Summarise ticket 7")
run.provenance.taint().sources  # ('mcp:tickets/get_ticket',)
```

- `Agent(provenance=True)` opens a new `Ledger` for each run; `provenance=ledger` shares one ledger across runs. Tool calls are decided with the ledger in context, on `run` and `arun`. `run.provenance` is the run's ledger.
- `GatedMcp(trust="untrusted")`, the default, records every result of the server in the ledger, error results and the text of a raised error included. `trust="trusted"` records nothing.
- Outside an agent, `with aeon.provenance.tracking() as ledger:` does the same for any code, and `ledger.add_untrusted(text, source="...")` records content from any source.

## The rule

`provenance_guard(sensitive=(), *, on_context=ALERT, on_sensitive=LIMIT, same_origin_ok=True)`:

| Situation | Finding |
|---|---|
| No ledger in context, or nothing untrusted in it | none |
| A tool in `sensitive`, after untrusted content | `on_sensitive` (`LIMIT`: the call waits for a human) |
| The same call, approved by a human | `on_context` (an approval never answers `on_sensitive=BLOCK`) |
| Any other action after untrusted content | `on_context` (`ALERT`: recorded, not stopped) |
| A tool that is not sensitive, of the MCP server that produced all of the untrusted content | none, with `same_origin_ok` |

The finding names the sources (`mcp:<server>/<tool>`), never the content or the argument values. Without a list of sensitive tools the rule only alerts. `LIMIT` does not move the agent to Safe State; pass `on_sensitive=Level.BLOCK` for the stronger reaction.

A shared ledger (`provenance=ledger`) never resets: an agent that serves several users with one ledger carries the taint of one conversation into the next. An agent called from inside another agent's tool (a team member) runs in the caller's context, so it uses the caller's ledger when it has none of its own.

## What the ledger keeps

For each piece of content: the source, the origin (the server), a SHA-256 digest, the length and the decision that produced it. It never keeps the text. It holds at most 256 entries; past that it counts what it dropped, and a ledger that dropped entries stays tainted for every action, the same origin included.

## What this does not do

See known limits 46 to 49. Taint is per run: a session's earlier turns, a team member's result handed to the coordinator and content the host puts in the prompt are not tracked. It does not say which argument came from the content, so expect alerts on actions that had nothing to do with it. A run without taint does not mean nothing untrusted reached the model: only sources that record into the ledger count. Value taint, which matches arguments against the content, comes in a later release.
