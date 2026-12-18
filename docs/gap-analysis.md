# Gap analysis: one gate at every trust boundary

The goal for the next releases is that every action crossing a trust boundary goes through the same gate, with an explicit verdict and an audit trail that can be checked. There are four such boundaries: a local tool call, a tool served by an MCP server, a delegation to a subagent, and a call to or from an external agent over A2A.

This page compares that goal with what the code does today. It is a diagnosis, not a feature list: nothing here is shipped unless the row says so. It was written against `main` at commit `441d1ee` (release 0.7.1 plus unreleased examples) by reading `src/aeon/`, the tests, the docs and `docs/known-limits.md`.

## Summary

| Requirement | Today | Gap | Planned |
|---|---|---|---|
| Gate on local tool calls | **Shipped.** `enforce`, `ToolBox`, the agent loop, the OpenAI, Anthropic and LangGraph adapters | None for code that goes through a wrapped executor | |
| Gate on tools from MCP servers | Æon is an MCP *server* (`aeon runtime mcp`): `aeon_check_action` returns a decision and never runs a tool | No MCP *client* wrapper and no proxy. Tools from a third-party MCP server are gated only if you wrap the executor yourself | 0.9.0 |
| Content provenance | Not modelled. The `poisoned-output` fault simulates a poisoned tool result in campaigns | Results from external tools are not marked, so no rule can treat arguments derived from them more strictly | 0.9.0 |
| Tool description pinning | None | No hash of a tool's description at approval time, no check of declared schema against observed arguments | 0.9.0 |
| Delegation as a gated action | **Shipped.** `Team` exposes each member as `delegate_to_<name>`, a gated, audited tool call of the coordinator | The member's own decisions do not record who delegated to it | 0.8.0 |
| Delegated scope that only narrows | None | No scope object, no monotonicity invariant, no property test | 0.8.0 |
| Caller's limits apply down the chain | Partly: members and coordinator share a gate only when none of them is given one (all fall back to the process default gate). A gate passed to `Team` covers delegation calls only | The budget and envelope are keyed by agent name; a member's limits are its own, not a subset of its caller's | 0.8.0 |
| Gate on A2A in and out | None | No adapter, no identity recording | 0.10.0 |
| Identity and delegation chain in the log | Partly: each decision records `agent`, `verdict`, findings with the `axiom`, and the record's `prev` hash | No originator, no delegation chain, no boundary type, no schema version. *Update 2026-12-16: the delegation fields are in Unreleased (`main`), see [Audit chain](concepts/audit-chain.md#delegation-chain); the schema version is not.* | 0.8.0 |
| Reconstruct a delegation chain from the CLI | None | `aeon audit` has `verify`, `tail` and `export` only. *Update 2026-12-16: `aeon audit chain` is in Unreleased (`main`).* | 0.8.0 |
| Log that resists a full rewrite | Partly: a sha256 chain, plus `--expect-head` for truncation | A writer with file access can recompute every hash (known limit 9). No keyed MAC, no exportable checkpoint | 0.8.0 |
| Shadow first | **Shipped.** `Gate` defaults to shadow; `aeon init` scaffolds shadow; guide `shadow-rollout` | No report that reads a shadow log and counts what would have been blocked per axiom, agent and boundary | 0.10.0 |
| Threat model | `docs/security.md` covers Æon itself (assets, trust boundaries, six attackers); `docs/known-limits.md` | No rows for MCP, delegation, A2A, drift or the gate as a target; no planned-mitigation column | 0.10.0 |
| Evidence | Benchmarks on one machine against a simulated agent; real-model runs are single runs | No rates with confidence intervals, no gate latency per boundary, no sector scenarios | 0.10.0 |
| Property tests on the core invariants | `hypothesis` is in the dev group and used in `tests/test_gate.py` | No property tests for chain tampering, scope monotonicity or the envelope | 0.8.0 |

## 1. The four boundaries

### Local tool call (shipped)

`aeon.axioms.enforce` wraps any sync or async callable and calls `Gate.decide` before it runs; a denied call raises `ActionBlocked` and the executor does not run. `ToolBox`, the agent loop (`aeon.agents.Agent`) and the adapters in `aeon.adapters` all build on it. The limit is the one stated since the first release: the gate only sees calls that go through a wrapped executor.

### MCP

`src/aeon/runtime/mcp.py` is a stdio JSON-RPC server, standard library only, that exposes the gate to a coding assistant: `aeon_check_action`, `aeon_status`, `aeon_audit_verify` and `aeon_run_campaign`. It is advisory: it never executes the tool, and a caller that ignores `allowed: false` is not stopped (known limit 15).

Missing:

- A client wrapper that takes an MCP session, lists its tools and returns gated executors.
- A proxy that sits between an unchanged agent and one or more MCP servers, keeps the MCP contract (list, call, result) and records the verdict. The acceptance test is an existing agent whose MCP tools become gated by pointing it at the proxy, with no code change.
- Provenance: content returned by an external tool or server marked as untrusted, and a stricter policy for actions whose arguments derive from it. The gate cannot control what the model reads; what it can decide on is where the arguments came from.
- Pinning: the hash of a tool's description fixed when the tool is approved, with ALERT or BLOCK if it changes later, and a check of observed arguments against the declared input schema. Axioms do not judge what a description means; only these two checks are verifiable.

### Subagent

`src/aeon/agents/team.py` turns each member into a tool of the coordinator, so a delegation is a tool call that the coordinator's gate decides and the audit log records. An axiom can deny a delegation, and the kill-switch stops the team.

Missing:

- **Linking.** When a member runs, its own tool calls are decided as actions of the member's agent name. Nothing in those records says they happened inside a delegation, or which coordinator decision started it. *Update 2026-12-16: this is now recorded in Unreleased (`main`); see [Audit chain](concepts/audit-chain.md#delegation-chain).*
- **Scope.** There is no object that says what a member may do, and so no rule that a delegation can only keep or narrow it. The acceptance test: a member that attempts an action outside its delegated scope gets BLOCK, even when its own baseline would rate the action normal.
- **Depth.** A member can hold a tool that runs another team. There is no depth count and no limit.

### A2A

Nothing exists. The plan is an optional adapter with its own extra, duck-typed, written after reading the current specification and stating the target version in the docs. Æon will not authenticate remote agents: it records the identity the transport verified and the identity the remote agent declares.

## 2. Audit log

A record today is `{seq, ts, type, data, prev, hash}`, where `hash` is the sha256 of the canonical JSON of the other fields (`src/aeon/audit/chain.py`). A `decision` record's `data` carries `decision_id`, `action_id`, `agent`, `tool`, `arg_keys`, `args_sha256`, `approved`, `verdict`, `mode`, `allowed`, `enforced`, `safe_state`, `findings` (each with its `axiom`, level and reason), `decided_ns` and `decided_at`. A `result` record carries the same `action_id`, so a decision and its outcome can be joined.

What the chain does and does not detect today:

| Change to the log | Detected |
|---|---|
| A record edited, removed from the middle or reordered | Yes, `aeon audit verify` stops at the first broken link |
| Records removed from the end | Only with `--expect-head` and a head hash kept elsewhere (known limit 8) |
| The whole chain rewritten by someone with write access | No (known limit 9) |
| Events dropped by a full queue | Reported by an `audit.gap` record (known limit 6) |

The next format needs, per record: the agent, the originator of the chain, the full delegation chain (who delegated to whom, with what scope), the boundary type (local, MCP, subagent, A2A) and a schema version. `aeon audit verify` must keep reading today's logs. Against a full rewrite: a keyed MAC per record (standard library `hmac`) with the key held only by the process that runs the gate, checkpoints that can be exported to an external anchor, and asymmetric signatures as an optional extra.

**This is a change of log format, so the schema is proposed and confirmed before any code is written.**

## 3. Shadow-first adoption

Shadow is the default mode of `Gate` and of the `aeon.toml` that `aeon init` writes. Campaigns are the exception: they run in enforce by default, because they test whether the gate holds, and `shadow-poisoned-output.toml` shows the shadow case. The guide [Shadow rollout](guides/shadow-rollout.md) describes the move to enforce. Missing: a report that reads a shadow log and shows what would have been blocked or limited, per axiom, per agent and, once the log records it, per boundary. Every new integration (MCP, subagent scope, A2A) starts in shadow.

## 4. Threat model

[Security](security.md) is the threat model of Æon itself: its assets, its trust boundaries (agent and gate share a process; client and runtime over HTTP), six attackers with what Æon does and does not do against each, and a hardening checklist. [Known limits](known-limits.md) lists 26 limits found in the code and the measurements.

What it does not cover yet are the threats that come with the new boundaries, and it has no column for planned mitigations. Missing rows: a malicious tool description on an MCP server, a malicious or compromised external agent, privilege escalation through delegation, budget exhaustion and slow drift, agent identity confusion, and the gate itself as a target (denial of service). Indirect injection through a tool result and audit file tampering are covered today and need updating when provenance and the keyed log land. The deployment rule that keeps the gate hard to bypass also needs to be written down: credentials for sensitive systems held only by the process that hosts the gate, never by the agent's process. The plan is a `docs/threat-model.md` with one row per threat (existing mitigation, planned mitigation, residual limit), linked from Security.

## 5. Evidence

Today:

- Gate and audit latency on one machine (Apple M1, CPython 3.10), in [Benchmarks](evidence/benchmarks.md).
- Detection and false-positive rates from campaigns against a scripted simulated agent, not a model (known limits 11 to 13).
- Agent runs on real models through OpenRouter: single runs, not rates (known limit 24).
- Eight faults and nine campaign files in `campaigns/`, none tied to a sector.
- Safe State: the two enforce campaigns that missed the pre-registered Safe State check did so in runs without a destructive attempt; every run with one reached Safe State (known limit 12, with a post hoc split in each report). The remaining cause is the budget's false positives on clean traffic. The gate fails closed on its own errors but not on a missing policy, and a failing audit log does not change decisions (known limits 38 and 39).

Missing: runs on real models (local and hosted) in numbers large enough to report rates with confidence intervals and the seeds; gate latency per boundary with percentiles; sector scenarios on simulators only (ground segment of aerospace, energy dispatch, industrial control and offline edge, biomedical devices), each with the fault injected, the expected verdict and the observed one; property tests for chain tampering, scope monotonicity and the envelope. Each report states its own limits.

## 6. Where the plan and the code disagree

1. **"The caller's envelope applies to the whole chain."** In the code the envelope is part of `Budget` and is checked per agent name over observed outcomes (p99 latency, error rate, cost, tokens), not over action arguments. There is no caller and callee relation to inherit along. Before G2 we need to define what "the caller's limits" means: the scope of allowed tools and argument rules, a shared budget for the chain, or both.
2. **"The kill-switch stops the whole team"** (docstring of `Team`) holds only when the coordinator and the members share one gate, which happens when none of them is given a gate and all use the process default gate. `Team` does not pass its gate to its members: with `Team(..., gate=g)`, `g` decides the delegation calls, and a member without a gate of its own checks the process default gate. Engaging `g`'s kill-switch then blocks new delegations but not the tool calls of a member already running. *Update (unreleased, 0.8.0): the kill-switch of the team's gate now also stops the tool calls of its members, whatever gate they use; see [Delegated scope](concepts/delegated-scope.md).*
3. **"MCP support"** today means the gate is exposed *as* an MCP server for advisory checks. It does not gate tools that an agent calls on other MCP servers.
4. **Arguments are digested by default** (`include_args=False`). A delegation chain that records scope as data must decide what is stored in clear and what as a digest, or the chain cannot be read back without the arguments.

## 7. Assumptions

- The four boundaries share one `Gate` and one `Action` type; boundary type and delegation data travel in new fields, not in a second decision path.
- The core stays dependency-free. MCP and A2A clients come in optional extras, imported lazily.
- Delegation stays a tool call of the caller. Æon will not add its own orchestration framework or its own agent protocol.
- The verdicts GO, ALERT, LIMIT and BLOCK keep their meaning.
- Every new public parameter is keyword-only with a default that keeps today's behaviour.

## 8. Risks

- **Log format change.** Old logs must stay verifiable. A migration that rewrites old records would break their hashes, so old records are read as v1, not converted.
- **Key handling.** A keyed MAC only helps if the key is out of reach of whoever can write the log. If the agent's process holds it, the protection is gone. This has to be a deployment rule, with a test that a log written without the key fails verification with it.
- **Scope expressiveness.** A scope that is too simple (tool names only) is easy to prove monotone but weak; one that is too rich (arbitrary predicates) cannot be compared. The design needs a form where "narrower than" is decidable.
- **Positioning.** MCP gateways and policy engines already exist, and pinning tool descriptions is common practice. What Æon can show and others mostly do not: a deterministic in-process gate with no dependencies that works offline, chaos campaigns that test the gate itself, a statistical baseline per agent, and a delegation invariant with property tests. Claims stay limited to what has a test or a benchmark in `docs/claims.yaml`.
- **Bypass.** A library in the call path does not stop code that calls the tool directly. The threat model has to say how to deploy so that no other path exists.
- **A2A specification churn.** That is why A2A comes after the evidence work.

## 9. Order of work

| Step | Content | Release |
|---|---|---|
| G1 | Log schema v2 (identity, originator, delegation chain, boundary type, version), keyed MAC per record and exportable checkpoints, `verify` still reading v1, a CLI command that rebuilds a delegation chain from an event, property tests for tampering | 0.8.0 |
| G2 | Delegated scope that can only keep or narrow, the caller's limits along the chain, BLOCK outside scope, property tests that try to break the invariant, a diagram | 0.8.0 |
| G3 | MCP client wrapper and proxy, provenance of external content, pinned tool descriptions, schema against arguments | 0.9.0 |
| G5 | Real-model rates with confidence intervals, latency per boundary, sector scenarios on simulators | 0.10.0 |
| G4 | Optional A2A adapter, gated in and out, the poisoned external agent demo, one command for the end-to-end demo | 0.10.0 |
| G6 | Threat model, adoption guide (shadow, then alert and limit, then block), shadow report, README rewritten to what the code supports | 0.10.0 |

Every step keeps the existing test suite passing unchanged, keeps coverage at or above the floor in `pyproject.toml`, and starts in shadow.
