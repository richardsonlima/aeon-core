# Upgrade from 0.8.0

!!! warning "Unreleased"
    This page describes `main`, which will be the next release. It is not on PyPI yet.

No public name was removed and no existing parameter changed; what is new is opt-in. The security fixes do change what some programs do. Check the points below, run your tests, and start with the gate in shadow mode if you are not sure about a rule.

## A rule with a single name now applies

`deny_tools("delete_file")`, with a string instead of a list, was read letter by letter, so the rule did not stop `delete_file`. It now means one name. Find such rules in your project:

```bash
grep -rnE "(deny_tools|allow_tools|require_approval|protect_paths)\( *['\"]|tools=['\"]|args=['\"]" --include='*.py' .
```

Each match is a rule that did not do what it says (`allow_tools` refused more than it should; the others let actions through) and that applies after the upgrade. Rules written with a list, a tuple or a set do not change.

## Two rules with one name both apply

With 0.8.0 the later of two rules with the same name replaced the earlier one, and built-in rules are named after their kind: of two `deny_tools(...)`, or two `deny_arg_pattern(...)`, only the last one worked. Both now apply, so calls that the first one should have stopped are stopped. `aeon axioms list` shows the rules of a project; a name that ends in `_2` is one of these. Give each rule a `name=` to keep the names in your log stable. In a log or a noise file from before the upgrade, `deny_tools` meant the last of the two; now it is the first.

If your code calls `gate.axioms.add(...)` to change a built-in rule that has no `name=`, use `gate.axioms.replace(...)`: with `add` the old one now stays. With a name you chose, `add` still replaces the rule, and now logs a warning.

After `importlib.reload` of a module whose `@axiom` function you edited, the old rule can stay next to the new one. Restart the process to drop it. Axiom files listed in `aeon.toml` are not affected.

## Approvals and gates in the agent SDK

- `continue_run(run, {"tool": True})` raises `ValueError` when more than one pending call uses that tool. Answer each one by its `call_id`, or all with `approve=True`.
- A pause can be resumed once. A second `continue_run`, or one after a resumed stream was dropped, raises `ValueError`. If the run paused again in the meantime, `approve=True` or a tool name answers the new pause, so a service that retries requests should answer by `call_id`.
- A gated action inside a tool that needs approval no longer pauses the run. Put `require_approval` on the tool the model calls.
- `Agent(model, toolbox, gate=g)` raises `ValueError` when the `ToolBox` has another gate. Pass the gate to the `ToolBox`.
- Agents with `enable_agentic_memory` that shared a `ToolBox` saved every memory in the `db` of the agent created last. Each now uses its own `db`. Memories already in the wrong one stay there: move them yourself if you need them.
- An output guardrail can be called twice for one answer when you use `output_schema`: once as sent and once without needless JSON escapes. A guardrail that counts its calls sees both.

## Rules on arguments see more

`deny_arg_pattern` and `protect_paths` search strings at any depth of lists and mappings, and rules see the `**kwargs` of a function wrapped with `enforce` by name. Calls that such a rule should have stopped are now stopped. Run it in shadow first and read `aeon audit shadow-report`.

With `guard_tools`, a value sent under an alias of the tool's schema is also shown under the parameter's own name, so a rule on that name now applies to it.

## Tools from `guard_tools` go through the gate on every path

With 0.8.0 only `invoke` and `ainvoke` were checked. `run`, `arun` and direct calls are now decided by the gate, too. A tool object that is not a LangChain tool comes back as a proxy, and what the proxy cannot gate (`batch`, `stream`, `func`, `bind`, `with_retry`, `pipe`) raises `AttributeError`. Use `invoke` or `ainvoke`, or build the graph on `ToolNode`, which already worked. See [Wrap a LangGraph agent](../guides/langgraph.md).

## `aeon audit verify` refuses more edits

A record with a repeated key, an unknown field, a malformed `kid` or `mac`, or a decimal number written with other digits now breaks the chain. The log never writes such a record, so a log that nobody edited gives the same result as before, whatever release wrote it. One known exception fails in both versions: a log written with `include_args = true` whose arguments held a dictionary with integer keys.

The format of the log did not change. The new release continues a log from 0.8.0, and 0.8.0 can verify it if you go back.

## Your own audit sink or log reader

- A field that cannot be stored as JSON is now `{"unserialisable": true, "repr": "..."}` in its place, with `"unserialisable": true` in the record. Before, that form replaced the whole record, or there was no record.
- With `include_args=True` your sink gets the arguments as the log stores them: a tuple as a list, other objects as their text. Redact by argument name, not by type.
- An export of a log with a damaged line has an `audit.damaged` entry in its place.
- `aeon audit tail` and the other commands that print a log show control and text-direction characters as `<U+XXXX>`. `--json` output is the same.

## Functions wrapped with `enforce`

- A plain function with a parameter named `self` or `cls` now shows it to the rules. Only the receiver of a method is hidden.
- An object with an async `__call__` is awaited inside the decision, so its errors and its nested actions are recorded.

## Budgets and campaigns are checked before they run

- `Budget` raises `ValueError` for NaN, for a value that is not a number, and for a `window` or `repeat_lookback` that is not an integer. Infinity still turns a threshold off.
- A campaign or a fault with a value of the wrong type raises `ValueError`. `safe_state = "no"` used to count as true: write `false`.
- Over HTTP and in `aeon_run_campaign`, a campaign whose injected delays could add up to more than 600 seconds is refused. `aeon chaos run` has no such limit.
- `POST /v1/actions/result` refuses an infinite latency or cost, and more than 10^12 tokens.

## `aeon.toml` refuses more mistakes

These had no effect, or the wrong one, with no notice. They are now a `ConfigError` that names the file, so run `aeon axioms list` once before you restart a service:

- An unknown key in `[aeon.audit]` or `[aeon.chaos]`, such as `protectkey = true`.
- A setting of `[aeon]` next to that table instead of inside it: `mode = "enforce"` above `[aeon]` left the gate in shadow mode.
- Text where `true` or `false` is expected. `include_args = "false"` used to count as true.

## After the upgrade

```bash
aeon version
aeon doctor          # config, axioms, audit log, and MCP servers reached without the proxy
aeon audit verify
```

The full list of changes is in the [changelog](../changelog.md).
