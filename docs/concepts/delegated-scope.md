# Delegated scope

A delegated scope limits what an agent may do while it works for another one, and it can only keep or narrow what the delegator may do. A member of a `Team` cannot be given more reach than the team has, whichever gate it uses and whatever a human approved for the delegation.

## The rule

A `Scope` is a frozen value with exact tool names (no wildcards):

| Field | Meaning |
|---|---|
| `tools` | The tools allowed. `None` means this level has no allow-list. |
| `deny` | Tools never allowed. Deny always wins. |
| `max_depth` | The deepest delegation level allowed. `None` means no limit; `0` allows no delegation. |
| `max_calls` | The most decisions the gate may take inside the scope, blocked calls included. `None` means no limit. |
| `mode` | The least strict mode inside the scope: `enforce` makes every gate in the context enforce. |

The tools a scope permits are `tools - deny`. `a.narrow(b)` intersects the allow-lists, unites the deny lists, takes the smaller limits and the stricter mode, so the result is within both. `a.is_within(b)` says whether everything `a` permits `b` permits too. `a.to_dict()` is a canonical form (sorted names) that two equal scopes share.

## How it is checked

```mermaid
flowchart LR
    T["Team(scope=..., scopes=...)"] -->|"delegate_to_m (gate of the team)"| D["delegated(scope, agent='m')"]
    D --> S[("stack of scopes<br/>in a ContextVar")]
    M["member's tool call"] --> G["member's Gate.decide"]
    S --> G
    G -->|"every level must permit"| V{"verdict"}
    V -->|"any level forbids"| B["BLOCK: scope, scope-depth, scope-calls"]
    V -->|"all levels permit"| R["the gate's other rules decide"]
```

`delegated(scope, agent=..., gate=None)` pushes a level onto a stack kept in a `ContextVar`. Every `Gate.decide` in that context, whichever gate it is, checks **every** level of the stack, inside the same error handling that blocks on failure. An action is allowed only when all levels allow it, so a level can add restrictions but nothing below it can remove one. The findings use the axiom names `scope` (tool outside the scope), `scope-depth` (more levels than `max_depth`) and `scope-calls` (more decisions than `max_calls`).

Scope findings ignore `approved`: approving a delegation lifts a `LIMIT` on that one delegation, and the member's own actions are created unapproved, so nothing a human approved for the coordinator reaches the member.

The effective mode is the strictest of the gate's mode and the modes of the open levels, and the kill-switch of any gate in the stack stops the action. A kill-switch of another gate stops the call but does not put the agent in Safe State, so releasing it lets the agent run again without a `reset`. That is how a team that runs in `shadow` can still have its member enforced: the scope's mode, or the mode of the delegating gate, applies to the member's own gate.

## With a team

```python
from aeon.agents import Agent, Team
from aeon.axioms import Gate, Scope

team = Team(
    [researcher, writer],
    model,
    gate=Gate(mode="shadow"),
    scope=Scope(deny=frozenset({"wire_transfer"})),  # ceiling for every member
    scopes={"researcher": Scope(tools=frozenset({"search"}), max_calls=20)},
)
```

- `scope` is a ceiling for the members, not for the coordinator, so the `delegate_to_*` tools stay callable. A member's scope is `scope.narrow(scopes[name])`.
- `scopes` is keyed by member name. A name that is not a member raises `ValueError`.
- `max_calls` in a team's scope counts per member for the life of the `Team` object, across delegations: `Team(scope=Scope(max_calls=5))` allows five decisions per member in total, not five per delegation. Build a new `Team` for a new budget.
- With either one set, the team gate's mode is also the least strict mode for the members.
- With neither set, the behaviour is the one from before, except that the kill-switch of the team's gate now stops a member's tool calls whatever gate the member uses.
- A block outside a team works the same way: `with delegated(Scope(...), agent="x", gate=my_gate): ...`. Open it in a plain function or a coroutine, never around a `yield`; from a generator it raises `RuntimeError`.

## Resuming a paused member

A member that pauses for approval is resumed by the coordinator's run, outside its scope: the level is closed when the member's run returns. If you resume it yourself with `member.continue_run(...)`, open the same scope around the call:

```python
with delegated(scope, agent=member.name, gate=team_gate):
    member.continue_run(paused_run)
```

Without the block the resumed call is limited only by the member's own gate. The scope ignores approval, so an approved call outside the scope is still blocked.

## In the audit log

A delegation shows up in the log. Decisions a member takes inside a scope are recorded with `boundary: "subagent"` and a `scope_sha256` digest of the open scopes, and a `Team` writes `delegation.start` and `delegation.end` records around each member run. Each decision names its parent, so `aeon audit chain` rebuilds the path from a member's call back to the coordinator's decision. See [Delegation chain](audit-chain.md#delegation-chain).

## Limits

The scope lives in the process and in the context that opened it. [Known limits](../known-limits.md) lists what it does not cover: calls that cross HTTP or MCP, threads a tool starts itself, a `SHADOW` gate that only records, the Safe State a BLOCK causes, and how a `Workflow` step sees it.
