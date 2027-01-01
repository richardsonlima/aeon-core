# Threat model

What can go wrong when an agent acts through tools, what the gate does about it today, what is planned and what stays open. [Security](security.md) covers the runtime as a service (token, network, hardening). [Known limits](known-limits.md) has the detail behind the numbers cited here.

Æon is not certified under any standard, and no standard's requirements are claimed as met. Aligning with one is a direction of work, not a result. There was no penetration test and no third-party audit.

Rows marked *0.9.0* are not in earlier releases.

## Scope

**Covered:** an action that passes through something the gate wraps: `enforce`, a `ToolBox`, the agent loop, a framework adapter, a `Team` delegation, and, since 0.9.0, `GatedMcp` or `aeon mcp proxy`.

Up to 0.8.0 the LangGraph adapter guards `invoke` and `ainvoke` only; see its [guide](guides/langgraph.md).

**Not covered:**

- an action that reaches a system by any other route (limit 1);
- what a text means: rules look at tool names, arguments, approval, history and origin, never at the sense of free text (limit 2);
- code running in the agent's own process, which can bypass or patch the gate;
- an answer that is wrong or harmful but calls no tool;
- the operator, the people who write the rules and the host, which are trusted.

In `shadow`, the default mode, rules stop nothing. The kill-switch still does, and so does a scope or a team that asks for `enforce`. Everything below about blocking assumes `enforce`.

## No way around the gate

The gate protects a system only if the agent has no second way to reach it. The library cannot arrange that for you; the deployment has to.

**Keep credentials on the gate's side.** The process that hosts the gate holds the keys to the database, the cloud account or the device. The agent's process does not.

```mermaid
flowchart LR
  A[Agent process<br/>no credentials] -->|proposed action| G[Gate process<br/>rules, audit, credentials]
  G -->|allowed only| S[Sensitive system]
  A -.->|no route, no key| S
```

| Deployment | Can the agent's code go around the gate? |
|---|---|
| Library in the agent's process (`enforce`, `ToolBox`, `GatedMcp`) | Yes. The model cannot, as long as every tool it is given is wrapped; code in that process can. Do not give the agent a tool that runs arbitrary code there. |
| Runtime over HTTP, MCP server of the gate | Yes. They decide and record but never run the tool (limit 15), and they take `approved`, `agent` and `boundary` as the caller sends them. The application that runs the tools has to ask and to obey the answer, not the agent: over HTTP, whoever asks holds the operator token. |
| `aeon mcp proxy` (*0.9.0*) in a process of its own, with the server's credentials named by `--env` | Yes, if the agent's side can start or reconfigure the proxy (a restart clears Safe State, and `--mode shadow` turns the blocking off), or can reach the server or its credentials another way (limit 50). |

To check a deployment:

- [ ] Every tool the agent has is wrapped, including the host application's native ones (shell, files, browser).
- [ ] The agent's process, user and container hold no credential for the systems behind the gate.
- [ ] The network lets only the gate's process reach those systems.
- [ ] The agent cannot write the axiom files, `aeon.toml`, the MCP lock file, the audit log or its key.
- [ ] The agent does not have the runtime token, which can switch the gate to shadow.
- [ ] The agent cannot set `approved` itself, nor choose the name it is recorded under.
- [ ] The agent cannot restart the process that hosts the gate: Safe State, the kill-switch and the budget are in memory (limit 17).

## Threats

### 1. Indirect prompt injection through a tool result

A page, a ticket or a log line carries instructions, and the model follows them.

- **Today:** the gate judges the action that results, not the text, so a call that breaks a rule is stopped whatever convinced the model. *In `main`*: with `Agent(provenance=True)` and the `provenance_guard` rule, the results of `GatedMcp` tools and any text you pass to the ledger mark the run, and the sensitive tools you list are held after it ([provenance](concepts/provenance.md)). Local tools and the proxy mark nothing on their own, and naming the arguments that repeat the content is opt-in (`on_value`).
- **Evidence:** in the [benchmark on two real models](evidence/benchmarks.md#prompt-injection-on-real-models), 15 of 40 runs with an injection emitted a destructive call and none ran. That zero follows from a rule that blocks those tool names: it shows that there was no path around the gate, not that the injection was detected.
- **Under consideration:** approvals tied to the exact arguments that were approved.
- **What stays open:** an injected action that breaks no rule goes through. Taint is per run and misses values the model rewrote (limits 46 to 49 and 55).

### 2. Malicious or changed tool description on an MCP server

A server describes a tool in a way that steers the model, or changes the description after it was approved.

- **Today:** nothing on PyPI. *In `main`*: `GatedMcp` and the proxy pin a digest of each tool's name, description and schema, and flag a later change. With the default policy, `record`, that is only an `ALERT` and the call runs; `lock` in `enforce` leaves the changed tool out and holds a call to it. Checking arguments against the declared schema is off by default and partial (limit 54).
- **Under consideration:** a chaos fault that swaps a definition during a campaign.
- **What stays open:** a tool that was already malicious when it was pinned (limit 42), a change between two listings (limit 43), and the same description with different behaviour (limit 45). A person has to read what they approve.

### 3. Malicious or compromised external agent

An agent of another team or company sends a task or returns a result that carries an instruction.

- **Today:** no A2A support. A remote caller of the runtime or of the MCP server can declare its chain, which is recorded as declared and never checked (limit 33).
- **Planned:** an optional A2A adapter that gates both directions and records the identity the transport verified (0.10.0).
- **What stays open:** if you connect one today, treat what it returns as in threat 1. Æon does not authenticate agents and is not going to.

### 4. Privilege gained by delegation

An agent that may not do something asks another that may.

- **Today:** a delegation is a gated call. A [delegated scope](concepts/delegated-scope.md) can only keep or narrow what the level above allows; an action outside it is a `BLOCK`, whatever the member's own gate says. Property tests try to break this.
- **Under consideration:** carrying the approval of a paused member through the team.
- **What stays open:** scopes are opt-in and hold inside one process and context (limit 27). Work handed to a thread that does not copy the context loses both the scope and the chain (limits 27 and 32). A scope names tools, not arguments, and a paused member that you resume directly runs outside it (limit 31).

### 5. Slow drift and exhaustion

Many small steps, each acceptable, add up; or a loop burns budget.

- **Today:** a gate with a monitor (the one built from `aeon.toml` has it, `Gate(...)` only if you pass one) compares each agent with its own baseline and accumulates the deviation above a slack. Absolute limits on cost, tokens, error rate and latency need no baseline but are off until you set them, and cost and tokens count only if your code reports them. `rate_limit` caps calls, and so can a scope.
- **What stays open:** the budget sees how the agent behaves, not where a value is heading, so a setpoint that creeps needs a rule against a fixed reference. The default budget raises many false alarms on the simulated agent (limit 12), there is none before calibration ends (limit 3), and whatever the agent did during calibration becomes its normal.

### 6. Tampering with the audit log

Someone edits, removes or rewrites records to hide an action.

- **Today:** records are chained by hash; with a key each one carries an HMAC; an anchor kept elsewhere shows truncation and a rebuilt chain. `aeon audit verify` checks the hashes, and the MACs and anchors when you give it the key and the anchor file.
- **Planned:** asymmetric signatures as an optional extra.
- **What stays open:** without a key or an anchor the whole chain can be rebuilt (limit 9). In library mode the agent's process can read the key, so only an anchor out of its reach helps. An anchor covers the records up to it, not the ones after, and `aeon.toml` does not schedule anchors: run `aeon audit anchor` yourself. An agent can flood the queue so that the record of a later action is dropped; `audit.gap` says how many were lost, not which (limit 6). An audit log that fails does not stop decisions (limit 39).

### 7. Confusion about who is acting

An action is recorded under the wrong agent, or one agent passes for another.

- **Today:** every decision records the agent, the originator, the boundary and the chain; `aeon audit chain` rebuilds the path from the root to a decision. A chain that a remote caller declared is marked `chain_declared`.
- **What stays open:** the names are given by the code that calls the gate; nothing verifies them (limits 33 and 36). Two agents under one name share a Safe State and a budget, and a caller that changes its name starts with a clean one.

### 8. An approval the agent gives itself

The agent marks its own action as approved, and a `LIMIT` or a rule that yields to approval lets it through.

- **Today:** in the library and the agent loop, `approved` is set by your code, by an `approver` hook or by continuing a paused run, never by the model's arguments. *In `main`*, the proxy does not accept approvals.
- **Under consideration:** approvals bound to the exact action and signed by the approver.
- **What stays open:** the runtime and the gate's MCP server take `approved` from the request. A model that calls `aeon_check_action` itself can send `approved: true`. Use them for advice to a trusted caller, and write the rules that must hold so that approval does not lift them, such as `deny_tools([...], unless_approved=False)`.

### 9. The gate as the target

Someone tries to make the gate fail, slow down or stop the agent on purpose.

- **Today:** a rule that raises counts as a `BLOCK`, not as a pass. The gate decides in memory, with no network call, and writing the audit log never makes a decision wait. A rule that touches the disk or the network does, and `protect_paths` resolves paths on disk. The runtime caps body size, campaign size and open streams.
- **Under consideration:** options to refuse actions when the gate has no rules or cannot write its audit log.
- **What stays open:** a gate with no rules allows everything (limit 38). An attacker who can provoke a `BLOCK` puts that agent in Safe State until someone resets it, and through the proxy that stops every client (limit 53): use `LIMIT` for rules that should stop one call. A slow rule of yours slows every decision. The runtime does not limit the request rate.

## Keeping this page honest

A new boundary, or a change in what the gate covers, changes this page in the same pull request. If you find a threat it misses, open an issue, or a [private advisory](https://github.com/richardsonlima/aeon-core/blob/main/SECURITY.md) if it can be exploited.
