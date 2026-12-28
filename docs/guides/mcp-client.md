# Gate the tools of an MCP server

!!! warning "Unreleased"
    Unreleased: in `main`, not on PyPI yet.

`aeon.mcp.GatedMcp` puts the gate in front of the tools of a third-party MCP server, and pins what each tool says about itself (name, description, annotations and schemas). It is standard library only: it does not import the `mcp` package, so it works with any client session that has two coroutines, `list_tools()` and `call_tool(name, arguments)`. The v2 `mcp.Client` (snake_case fields) and the v1 `ClientSession` (camelCase fields) both fit.

## What it does

- Each tool of the server becomes a function named `<server>__<tool>`. A call is decided by the gate as an `Action` with `boundary="mcp"` before the upstream tool runs. A `BLOCK`, or a `LIMIT` that nobody approved, in enforce mode means the server is never called.
- The model sees the server's full description and its `inputSchema`, not a signature derived from Python.
- Each tool's description and schema are hashed and compared with what you approved before. A change is recorded in the audit log (`mcp.pin_drift`) and, with the axiom from `axioms()`, turns into a finding on the call.

## Use

```python
import asyncio
from aeon.axioms import Gate
from aeon.mcp import GatedMcp, PinStore

pins = PinStore.load("aeon-mcp.lock.json")  # a missing file is an empty store
gate = Gate(mode="shadow")  # shadow first, as everywhere else


async def main(session) -> None:  # any session with list_tools / call_tool
    mcp = GatedMcp(
        session,
        server="files",  # [A-Za-z0-9_.-], no "__", not ending in "_"
        gate=gate,
        pins=pins,
        pin_policy="record",  # or "lock"
        allow={"read_file", "list_dir"},  # optional; deny={...} wins over allow
    )
    for spec in mcp.axioms():  # without this, drift is recorded but no verdict follows
        gate.axioms.add(spec)
    for change in await mcp.refresh():  # list, hash, compare, emit events
        print(change.kind, change.tool, change.changed)
    pins.save()  # keep what was recorded

    # tools for Agent(...), or a ToolBox for the OpenAI and Anthropic adapters
    agent_tools = mcp.tools()
    box = mcp.toolbox()
```

Both `tools()` and `toolbox()` return functions that work on the sync path (`agent.run`, `box.call`) and the async path (`agent.arun`, `box.acall`). The sync path runs the upstream call on the event loop where `refresh()` last ran, if that loop is still running in another thread, and otherwise on a loop in a thread of its own. A session is tied to the loop that opened it, so open it and call `refresh()` on the loop you will use. `close()` stops the thread; it does not close your session. The wrapper sets no timeout on an upstream call: a server that never answers keeps the caller waiting, so give the session a read timeout.

The functions decide on their own, so a call made through an `Agent` or a `ToolBox` is decided twice: once by the caller's gate and once by the wrapper's (they can be the same gate). Both decisions carry `boundary="mcp"`, and a human approval of the outer call carries over to the inner one only when the outer action is for the same tool at the `mcp` boundary with the same arguments, whatever the agent name of each. The inner decision carries the `agent` given to `GatedMcp` (`"default"` if none), and Safe State is kept per agent name, so pass the name of your agent there. Expect two decision records per call in the audit log.

A function handed out before a later `refresh()` dropped its tool (removed by the server, or rejected by the checks below) never reaches the server: the gate flags it (at `drift_level` under `lock`, `ALERT` under `record`) and the wrapper itself returns an error text even without the axiom. The text of an upstream result is cut at 200 000 characters, with a note saying how long it was.

## Pin policies

| Policy | First sight of a tool | Digest differs from the pin |
|---|---|---|
| `record` (default) | Pinned and recorded (`mcp.pin`). Trust on first use. | `mcp.pin_drift`, and an `ALERT` finding on each call. The tool stays available. |
| `lock` | Not pinned (`mcp.unpinned`). Finding at `unpinned_level` (default `LIMIT`). | `mcp.pin_drift`, and a finding at `drift_level` (default `LIMIT`). |

`record` detects a change and never stops the call: the model reads the new description and the call goes ahead with an `ALERT`. In `lock` mode with the gate in `enforce`, a tool that is unpinned or has drifted is also left out of `tools()` and `toolbox()`. In shadow it stays and the gate only records the finding. `LIMIT` puts the call on the approval path and does not move the agent to Safe State; pass `drift_level=Level.BLOCK` if you want the stronger reaction.

A pin is the pair `desc_sha256` (name, title, description, annotations) and `schema_sha256` (input and output schema), each the SHA-256 of canonical JSON. The order of keys, the order of the tools in a listing and `1` against `1.0` do not change a digest; any other change in the text does, including an added space or a look-alike letter. The `_meta`, `icons` and cache fields are not read. Annotations are recorded in the pin and never loosen a decision.

## The lock file

`PinStore` keeps a JSON file (`aeon-mcp.lock.json` by convention) with, for each server and tool, both digests and the whole approved definition. It is written to a temporary file and moved into place. An entry whose digests do not match its stored definition counts as unpinned and is listed in `store.invalid`, and `record` does not pin it again: it stays unpinned (`mcp.unpinned` with `reason: invalid_pin`) until you approve it; a file that is not valid JSON raises `ValueError` and is never read as an empty approval.

To accept a change, look at `pins.diff()`, then `pins.approve("files", ["read_file"])` and `pins.save()`. An approval takes effect on the next call without a new listing.

Each entry also says whether a person reviewed it: `reviewed` is false for a pin taken at first sight under `record`, and true after `approve` or `review`. `pins.unreviewed()` lists the pins nobody reviewed, and `pins.review("files", ["read_file"])` marks them reviewed without changing their definition. The flag is information for the operator, not a check: whoever can write the lock file can set it too (known limit 44).

## Check the arguments

`mcp.axioms(schema_level=Level.LIMIT)` adds a second rule, `mcp-schema:<server>`, that checks the arguments of each call against the input schema the server declared for the tool, before the call reaches the server. Arguments that break the schema (wrong type, missing required property, value out of range or not in `enum`, property the schema forbids) get `schema_level`; a property the schema does not declare and does not forbid gets `extra_level` (`ALERT` by default, `None` to let it pass). The reason names the path and what was expected, never the value. It is off by default.

The check covers `type`, `enum`, `const`, `properties`, `required`, `additionalProperties`, `items`, the size and range keywords, `uniqueItems`, `allOf`, `anyOf`, `oneOf` and local `$ref`. It never runs a regular expression: `pattern`, `format`, `not`, `if` and the other keywords are not checked, and an `mcp.schema_partial` event lists them per tool. A schema it cannot check (cyclic `$ref`, nested too deeply, over its work budget, for example an `enum` of tens of thousands of values) makes the rule raise, and the gate turns that into `BLOCK`. The same check works on any tool through `aeon.axioms.builtin.schema_check({"tool": schema})`.

It checks a call against what the server itself declared. That catches a malformed call before it runs; it does not tell whether a well-formed call is a good idea (known limit 54).

`GatedMcp(..., check_output=True)` also compares a result's structured content with the tool's output schema, with the same checker, and writes an `mcp.output_mismatch` event (paths and expectations, never values; a property name the schema does not declare shows as `*`, since such keys are often data) when it does not fit. The check never raises: if it fails, the event says `unchecked`. The call has already run and its result still reaches the caller: this is a record for the audit log, not a verdict. Results marked as errors, without structured content or of tools with no output schema are not checked.

## Events

`GatedMcp` writes these to the audit log through `Gate.emit`: `mcp.pin`, `mcp.unpinned` (a tool seen without a pin under `lock`), `mcp.pin_drift`, `mcp.tool_rejected`, `mcp.refresh`, `mcp.output_mismatch` (with `check_output`) and `mcp.schema_partial` (keywords of a tool's input schema that the argument check does not check). They carry the server label, tool names, digests and counts. Text from the server is stripped of control characters and cut to a fixed length, and argument values are never written.

## Limits on what it accepts

A tool is skipped, with an `mcp.tool_rejected` event, when its name is not `[A-Za-z0-9_.-]{1,64}`, when two names are the same after Unicode folding (both are skipped), when its description is over 16 384 characters, when its definition is nested deeper than 32 levels or is larger than 256 KiB, or when it holds values that are not JSON. At most 512 tools of a server are exposed, in name order. The qualified name is not checked against a provider's own rules for tool names: some accept at most 64 characters from `[A-Za-z0-9_-]`, so keep server labels short and without dots when the server's tool names are long or contain dots.

## What this does not do

See known limits 40 to 45: a wrapper in the library can be bypassed by code that calls the server directly, it does not see the host's own tools, a tool that was already altered when first seen is pinned as is, a swap between two listings is seen only at the next listing, whoever can write the lock file can approve anything, and a tool that keeps its description but changes its behaviour is not detected. With `trust="untrusted"` (the default) the results of the server are recorded in the run's provenance ledger when one is tracking: see [Provenance](../concepts/provenance.md).
