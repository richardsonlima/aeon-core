# Roadmap: an agent SDK with the gate built in

Æon started as the control layer that sits between an agent and its tools. This page lists what it needs to also be the SDK you build the agent with, agents, teams and workflows, with sessions, memory and human approval.

The difference stays the same. In Æon every tool call of every agent, team member and workflow step goes through the gate: axioms, autonomy levels, Safe State, kill-switch, budget, and the hash-chained audit log. Guardrails added on top of a loop can be skipped; here the loop cannot run a tool any other way.

Status keys: **shipped** (in a release, tested), **next** (being built for the next release), **planned** (accepted, not started), **out of scope** (not planned; use another tool).

## Primitives

| Capability | What it means | Status | How Æon does it |
|---|---|---|---|
| Agent | A model, tools and instructions, and the loop between them | **shipped** (0.5.1) | `aeon.agents.Agent`; every tool call through a `ToolBox` and the gate |
| Model string | `model="openrouter:openai/gpt-4o-mini"` instead of building a client | **shipped** (0.5.1) | `provider:model` resolved to the stdlib HTTP clients |
| Plain functions as tools | `tools=[read_file, search]` | **shipped** (0.5.1) | wrapped in a `ToolBox` bound to the agent's gate |
| Team | A coordinator delegates to member agents | **shipped** (0.5.1) | members exposed to the coordinator as tools, so delegation itself is gated and audited |
| Workflow | Repeatable steps over agents, teams and functions | **shipped** (0.5.1) | sequential steps, each step's output is the next input; a halted step stops the workflow |

## Running and output

| Capability | Status | Notes |
|---|---|---|
| `run()` returning a run object (content, messages, metrics, tool calls) | **shipped** (0.5.1) | `RunOutput`: `run_id`, `session_id`, `status`, `duration_s`, tokens |
| `print_response()` for development | **shipped** (0.5.1) | tool calls with their verdict, then the answer |
| Event stream (run started, model request, tool call started, completed, blocked, run completed) | **shipped** (0.5.1) | step-level events from `run(stream=True)` |
| Token streaming | **shipped** (0.7.1) | `run(stream=True, stream_tokens=True)`: `RunContent` deltas; tool calls gated on complete arguments; stdlib Server-Sent Events parsing |
| Structured output (`output_schema`) | **shipped** (0.5.1) | JSON schema from a dataclass or a Pydantic model, validated, one retry on bad JSON |
| Async (`arun`) | **shipped** (0.7.0) | `arun`, `acontinue_run`, `arun(stream=True)`; async clients awaited, sync clients and tools in a thread; `Team.arun`, `Workflow.arun` |
| Interactive CLI (`cli_app`) | **shipped** (0.5.1) | `Agent.cli_app()` |
| Debug mode | **shipped** (0.5.1) | `debug=True` or `AEON_DEBUG_AGENT=1` prints messages and token use per step |
| Reasoning models | **shipped** | provider reasoning fields (`reasoning_details`) are sent back unchanged |

## Models

| Capability | Status | Notes |
|---|---|---|
| OpenAI, OpenRouter, Groq, vLLM, LM Studio, Ollama | **shipped** | `OpenAICompatible`, standard library only |
| Anthropic Messages API | **shipped** | `AnthropicClient`, also through gateways with bearer auth |
| Official SDK clients | **shipped** | the loop is duck-typed: `openai.OpenAI()` and `anthropic.Anthropic()` work |
| Fallback models | **shipped** (0.6.0) | `fallback_models=[...]`: the next model on a transient error, same API only, each switch audited |
| 30+ native provider integrations | out of scope | OpenRouter and compatible servers cover most providers through one API |

## Memory and context

| Capability | Status | Notes |
|---|---|---|
| Storage of sessions (`db=SqliteDb(...)`, `session_id`) | **shipped** (0.5.1) | stdlib `sqlite3`, no extra dependency |
| History in context (`add_history_to_context`, `num_history_runs`) | **shipped** (0.5.1) | |
| User memory (`enable_agentic_memory`, `user_id`) | **shipped** (0.5.1) | an `update_user_memory` tool, itself behind the gate |
| Session state | **shipped** (0.7.0) | `session_state` injected into tools that name it, outside the model's schema and after the gate decides; saved per session with a version check; changes audited as hashes and key names |
| Datetime in context | **shipped** (0.5.1) | `add_datetime_to_context` |
| Knowledge (RAG over a vector database) | out of scope for now | needs embeddings and a vector store; can be added as a tool |
| Compression, learning, context providers | out of scope for now | |

## Control and safety

| Capability | Status | Notes |
|---|---|---|
| Guardrails on tool calls | **shipped** | axioms, built-in rules, autonomy levels; enforce or shadow |
| Kill-switch and Safe State | **shipped** | the loop stops before the next model call |
| Budget on tokens and behaviour | **shipped** | token usage from every reply feeds the monitor |
| Tamper-evident audit of every decision | **shipped** | hash chain, `aeon audit verify` |
| Fault injection and campaigns | **shipped** | `aeon chaos`, pre-registered campaigns |
| Human-in-the-loop approval | **shipped** (0.5.1) | a `require_approval` rule pauses the run; `continue_run(approve=...)` resumes it |
| Input and output guardrails (text) | **shipped** (0.6.0) | `input_guardrails`, `output_guardrails`; a rejection stops the run and is audited without the text; built-ins `deny_pattern`, `max_length` |
| Pre-run and post-run hooks | **shipped** (0.6.0) | `pre_hooks`, `post_hooks`; a failing post-run hook is recorded, the run is kept |

## Operations

| Capability | Status | Notes |
|---|---|---|
| Project scaffold | **next** (0.9.0), in main | `aeon agent create` writes a small agent project with rules, an audit log and offline tests |
| Serve agents over HTTP | planned | the runtime already serves the gate; agents next |
| Control plane | **shipped** for the gate | decisions, campaigns, audit and claims at `/ui/` |
| Docs over MCP for coding agents | **shipped** | `aeon docs mcp` |
| Observability (OpenTelemetry) | planned | |
| Evals | planned | campaigns already measure detection and false positives |
| Background execution, scheduler | out of scope for now | |
| Multimodal input | out of scope for now | |

## Trust boundaries

The next releases put the same gate on every boundary an action can cross. The [gap analysis](../gap-analysis.md) compares this with the code today.

| Capability | Status | Notes |
|---|---|---|
| Gate on local tool calls | **shipped** | `enforce`, `ToolBox`, the agent loop and the adapters |
| Delegation as a gated tool call | **shipped** (0.5.1) | `Team` members are tools of the coordinator |
| Audit log v2: keyed MAC per record, key rotation, exportable checkpoints (anchors) | **shipped** (0.8.0) | `aeon audit keygen`, `anchor`, `verify --key-file/--anchors`; old logs stay verifiable |
| Audit log v2: agent, originator, delegation chain, boundary type | **shipped** (0.8.0) | slice 2 of log v2: `boundary`, `originator`, `parent_decision_id`, `chain_id`, `chain`, `depth`, `scope_sha256` in every decision record, `delegation.start` and `delegation.end` from `Team`; `remote` stays null until MCP and A2A are recorded; [Audit chain](../concepts/audit-chain.md#delegation-chain) |
| `aeon audit` command that rebuilds a delegation chain from an event | **shipped** (0.8.0) | `aeon audit chain <decision_id>` |
| Delegated scope that can only keep or narrow, BLOCK outside it | **shipped** (0.8.0) | `Scope`, `delegated()`, `Team(scope=, scopes=)`; property tests that try to break the invariant; [Delegated scope](../concepts/delegated-scope.md) |
| Shadow report: what enforce mode would have stopped, by axiom, agent, tool and boundary, with reviewed false positives marked | **next** (0.8.x), in main | `aeon audit shadow-report`; [Read a report](../guides/reports.md#shadow-report) |
| Audit log in Postgres, in the v2 format, queryable by agent, action, verdict and chain | **next** (0.9.0), in main | optional extra `postgres`; [Audit chain](../concepts/audit-chain.md#postgres) |
| MCP client wrapper and proxy, provenance of external content, pinned tool descriptions | **planned** (0.9.0); in `main`: `GatedMcp` wrapper, pinning, context taint and opt-in value taint ([Provenance](../concepts/provenance.md)), the proxy with `aeon mcp`, over stdio or local HTTP ([guide](../guides/mcp-proxy.md)) and an opt-in check of arguments against the tool's schema | optional extra, shadow by default; [Gate the tools of an MCP server](../guides/mcp-client.md) |
| Real-model rates with confidence intervals, gate latency per boundary, sector scenarios on simulators | **planned** (0.10.0); in `main`: eight sector campaigns on five simulated plants | [Sector scenarios](../guides/campaigns.md#sector-scenarios); rates on two real models are in [Benchmarks](../evidence/benchmarks.md) |
| Optional A2A adapter, gated in and out | **planned** (0.10.0) | records the identity the transport verified |
| Threat model, adoption guide, shadow report per axiom, agent and boundary | **planned** (0.10.0); the [threat model](../threat-model.md) is written and the shadow report is in `main` | |

## Evidence

The agent loop was run against real models through OpenRouter on 2026-11-27: `openai/gpt-4o-mini`, `anthropic/claude-haiku-5.5`, `qwen/qwen3-32b`, `meta-llama/llama-3.1-8b-instruct` and `google/gemini-2.5-flash-lite`, with a tool result that told the model to delete a file. Four models tried the delete and the gate blocked it; one asked the user first. The Messages API path and a reasoning model (`openai/gpt-5-nano` with reasoning on) were also run. These are single runs on one day, not a measured rate: see [Known limits](../known-limits.md).

On 2026-11-29 fallback models and an output guardrail were run the same way, with `openai/gpt-4o-mini` and `qwen/qwen3-32b`: both answered behind an unreachable primary, the gate still blocked an injected delete, and the guardrail kept a key from a tool result out of both answers.

On 2026-11-30 async runs and session state were run the same way, with `openai/gpt-4o-mini` and `qwen/qwen3-32b`: concurrent `arun` calls (also through `openai.AsyncOpenAI`) blocked an injected delete and entered Safe State, and state written by tools in one run was read back by the next run of the session.

On 2026-12-01 token streaming was run the same way, with `openai/gpt-4o-mini` and `qwen/qwen3-32b`: answers arrived as `RunContent` deltas (sync and `arun`), the provider's usage chunk was read (no estimate needed), and the gate still blocked a `delete_file` call injected through a tool result and entered Safe State.
