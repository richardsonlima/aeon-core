# Provenance

!!! warning "Unreleased"
    Unreleased: in `main`, not on PyPI yet.

The gate does not control what the model reads. A tool of a third-party MCP server can return text that tells the model to do something the user never asked for. Provenance makes that visible to the gate: once untrusted content has entered a run, every later action of that run is decided knowing it.

There are two views of it. Context taint marks the run: after an untrusted result, `send_email` is marked whether or not its arguments came from that result. Value taint, off by default, marks the arguments that repeat a piece of that content. Both are deterministic: the same run gives the same marks.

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

`provenance_guard(sensitive=(), *, on_context=ALERT, on_sensitive=LIMIT, on_value=None, same_origin_ok=True)`:

| Situation | Finding |
|---|---|
| No ledger in context, or nothing untrusted in it | none |
| A tool in `sensitive`, after untrusted content | `on_sensitive` (`LIMIT`: the call waits for a human) |
| The same call, approved by a human | `on_context` (an approval never answers `on_sensitive=BLOCK`) |
| Any other action after untrusted content | `on_context` (`ALERT`: recorded, not stopped) |
| A tool that is not sensitive, of the MCP server that produced all of the untrusted content | none, with `same_origin_ok` |

The finding names the sources (`mcp:<server>/<tool>`), never the content or the argument values. Without a list of sensitive tools the rule only alerts. `LIMIT` does not move the agent to Safe State; pass `on_sensitive=Level.BLOCK` for the stronger reaction.

A shared ledger (`provenance=ledger`) never resets: an agent that serves several users with one ledger carries the taint of one conversation into the next. An agent called from inside another agent's tool (a team member) runs in the caller's context, so it uses the caller's ledger when it has none of its own.

## Which argument came from the content

With only context taint, every sensitive call after an untrusted result waits for a human. `on_value` compares the arguments with the content, so you can hold only the calls that carry something out of it:

```python
gate.axioms.add(
    provenance_guard(
        ["send_email", "http_post"],
        on_sensitive="ALERT",  # after untrusted content: recorded
        on_value="LIMIT",  # an argument repeats that content: waits for a human
    )
)
```

The higher of the two levels applies to a call that matches, so `on_value` alone never loosens the rule; lowering `on_sensitive` as above does. That is a trade: a value the model rewrote is then alerted, not held. Keep `on_sensitive="LIMIT"` when a missed call costs more than an extra approval.

The finding names the arguments and the sources, never the values: `arguments that repeat it: to (from mcp:tickets/get_ticket)`. Findings on tools that are not sensitive name them too, and stay at `on_context`.

What counts as repeating the content:

- the whole value, or one of its lines, when it appears there as a line, a quoted value or a word (8 letters or more, 4 digits or more, 7 characters or more when mixed);
- a distinctive piece inside a longer value: an email address, a URL or its host, a path, an identifier such as `INV-2026-310`, a hyphenated word, a number of 5 digits or more.

Case, compatibility forms (full-width letters), invisible characters, JSON escapes and HTML entities in the content are ignored. An ordinary word inside a sentence does not count.

The instructions of the agent and the user messages of the run are recorded as trusted text (`Ledger.add_trusted`), so an address the user typed is not marked even when the ticket repeats it. A prompt that a model wrote is not trusted: the task a team hands a member, a run started inside another agent's tool and every workflow step after the first. Neither is an earlier turn loaded from the session.

A long text argument, such as the body of a summary, usually repeats the content because that is its job. To decide on one argument only, write the rule yourself:

```python
from aeon.axioms import axiom
from aeon.provenance import current_ledger


@axiom(on_violation="LIMIT", tools=["send_email"], gate=gate)
def recipient_not_from_content(action):
    ledger = current_ledger()
    if ledger is None or action.approved:
        return True
    return "to" not in ledger.match(action.args).args
```

## What the ledger keeps

For each piece of content: the source, the origin (the server), a SHA-256 digest, the length and the decision that produced it. It never keeps the text. To compare values it also keeps a digest of each piece, keyed with random bytes that are never written anywhere and go away with the ledger; two ledgers give different digests for the same text. It holds at most 256 entries; past that it counts what it dropped, and a ledger that dropped entries stays tainted for every action, the same origin included. It compares against at most 65,536 distinct pieces; past that, every argument it cannot clear is marked.

## What this does not do

See known limits 46 to 49 and 55. Taint is per run: a session's earlier turns, a team member's result handed to the coordinator and content the host puts in the prompt are not tracked. Context taint does not say which argument came from the content, so expect alerts on actions that had nothing to do with it. A run without taint does not mean nothing untrusted reached the model: only sources that record into the ledger count. Value taint compares text: a value the model paraphrased, encoded, translated or put together from parts is not marked, so an argument without a mark is not proof that it is the user's own.
