# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to follow [Semantic Versioning](https://semver.org/) once it has a stable release. Until then, a minor release (`0.X.0`) closes a planned cycle and a patch (`0.X.Y`) carries fixes and small opt-in additions; see the Versioning section of `RELEASE.md`.

## [Unreleased]

## [0.9.0] - 2027-01-03

Highlights:

- **The gate in front of MCP servers.** `GatedMcp` in Python, or `aeon mcp proxy` for a client you do not change: every `tools/call` is decided before it reaches the server, and a tool whose description or schema changed since it was pinned is reported or refused.
- **Provenance.** What an untrusted server returned is recorded as such, and later sensitive actions of the run get a stricter verdict.
- **Shadow report.** `aeon audit shadow-report` says what enforce mode would have stopped, before you turn it on.
- **Security fixes, most of them for problems that are also in 0.8.0.** A rule given a single name as a string did not apply, of two rules with the same name only the later one did, some mistakes in `aeon.toml` were ignored with no notice, an approval could run more than was approved, and a reply from the model server could switch off a check. Read [Upgrade from 0.8.0](https://www.richardsonlima.com.br/aeon/docs/get-started/upgrade/) first: some programs will see calls stopped that used to run.

### Added

- Audit: the log can be kept in Postgres. `path = "postgresql://user@host/db"` in `[aeon.audit]`, `AuditLog(url)` and `--file URL` in every `aeon audit` command, with the new extra `postgres` (psycopg 3; the core stays free of dependencies). Records keep the v2 format, so MACs, anchors, `verify` and `export` work as with a file, and agent, tool, verdict, run, chain and decision ids are also indexed columns, checked against the record by `aeon audit verify`. A URL with a password is refused (use `PGPASSWORD` or `~/.pgpass`). An advisory lock keeps one writer per table, and a connection lost during a commit neither loses nor repeats events. `aeon doctor` checks the connection and the chain. See [Audit chain](https://www.richardsonlima.com.br/aeon/docs/concepts/audit-chain/#postgres) and known limit 16.
- MCP: `aeon.mcp.GatedMcp` puts the gate in front of the tools of a third-party MCP server and pins what each tool says about itself. It is standard library only and works with any client session that has `list_tools()` and `call_tool(name, arguments)` (the v1 and v2 field names both work). Each tool becomes a function named `<server>__<tool>`, usable in `Agent(tools=...)` and in a `ToolBox` (`tools()`, `toolbox()`); every call is decided by the gate as an action with `boundary="mcp"` before the upstream tool runs, on the sync and the async path. The model sees the server's full description and input schema. `PinStore` keeps a lock file (`aeon-mcp.lock.json` by convention) with the digests and the approved definition of each tool; `pin_policy="record"` pins at first sight and flags later changes with an ALERT, `"lock"` flags unpinned and changed tools at `LIMIT` by default and drops them from `tools()` in enforce mode. Events: `mcp.pin`, `mcp.unpinned`, `mcp.pin_drift`, `mcp.tool_rejected`, `mcp.refresh`. Through an `Agent` or a `ToolBox` a call is decided twice, by the caller's gate and by the wrapper's, and both decisions carry `boundary="mcp"`; an approval of the outer call carries over only for the same tool and arguments at the `mcp` boundary. A function whose tool a later listing dropped never calls the server, a tampered lock entry is never pinned again by `record`, and an upstream result is cut at 200 000 characters for the model. New helpers `ToolPin`, `PinChange` and `tool_digest`; new known limits 40 to 45 and the claim `mcp-pin-drift-detected`. See "Gate the tools of an MCP server" in the guides. Unreleased: the proxy, the `aeon mcp` command and provenance checks are not part of it.
- MCP proxy: `aeon mcp proxy --server NAME [--lock FILE] [--policy record|lock] [--allow T] [--deny T] [--env NAME] [--mode M] -- command [args...]` starts one MCP server as a subprocess and serves its tools over stdio under their own names, through `GatedMcp`, so every `tools/call` is decided by the gate from `aeon.toml` before it reaches the server. A refused call comes back as an `isError` result (the proxy cannot ask for an approval, so a `LIMIT` refuses too); other results pass through unchanged (cut to text above 4 MiB). Under `record` the lock file is written after every listing; `--timeout` bounds the start and each call. The server is started without a shell and gets only a few safe environment variables plus those named with `--env`; its command is never read from `aeon.toml`. `--url URL --header NAME=VARIABLE` reaches a server over streamable HTTP instead (https, or http on loopback; header values only from the environment). At start the proxy writes an `mcp.upstream` event with the transport, the program name or URL origin and the identity the server declared, never arguments or headers. When the server says its tool list changed, the proxy lists it again and tells the client. New commands `aeon mcp list`, `diff` (exit 1 on a change), `approve` (terminal only, shows full descriptions with hidden characters as `<U+XXXX>`, and also offers the first-sight pins nobody reviewed) and `status` (marks those pins). Lock entries carry `reviewed` (false for a pin taken by `record`, true after `approve`; a lock file without the key loads as not reviewed); `approve --json` reports `pinned` and `reviewed` apart; `PinStore.unreviewed()` and `PinStore.review()` are new. New extra `mcp` (`mcp>=2.3,<3`), imported only by the proxy; `all` includes it. Library: `aeon.mcp.proxy` (`McpProxy`, `UpstreamConnection`, `Upstream`, `upstream_env`). Guide "Put the gate in front of an MCP server", known limits 50 to 53, claim `mcp-proxy-gates-calls`. Unreleased.
- MCP proxy over HTTP: `aeon mcp proxy --listen [HOST:]PORT --listen-token VARIABLE` serves clients at `http://HOST:PORT/mcp` instead of stdio, so several clients can share one gate, one server and one audit log. Loopback addresses only; the bearer token is required, read from the environment and never logged or passed to the server; a request with a missing or wrong token (401) or a foreign `Host` or `Origin` (403) is refused before the gate. One JSON-RPC message per `POST`, one JSON answer, no session and no event stream (standard library, MCP versions up to `2025-06-18`). `SIGTERM` waits for the calls in flight (up to 10 seconds), stops the server and closes the audit log. Library: `Listen` and `serve_proxy(listen=)` in `aeon.mcp.proxy`. Unreleased.
- CLI: `aeon doctor` warns about MCP servers that the project's client configuration (`.mcp.json`, `.cursor/mcp.json`, `.vscode/mcp.json`, plus any file given with `--mcp-config FILE`) reaches without `aeon mcp proxy`. It prints server names only.
- Argument check against a tool's schema: `aeon.axioms.builtin.schema_check(schemas, *, level=LIMIT, extra_level=ALERT)` checks a call's arguments against the tool's declared JSON Schema (`type`, `enum`, `const`, `properties`, `required`, `additionalProperties`, `items`, sizes, ranges, `uniqueItems`, `allOf`, `anyOf`, `oneOf`, local `$ref`; standard library only, no regular expressions, bounded work). `GatedMcp.axioms(schema_level=None, extra_level=ALERT)` adds it as `mcp-schema:<server>` for the server's tools, off by default, and `aeon mcp proxy --check-args alert|limit|block` turns it on in the proxy. Reasons name the path and the expectation, never the value; a schema that cannot be checked gives `BLOCK`. New event `mcp.schema_partial` lists the keywords that are not checked. `GatedMcp(check_output=True)` and `aeon mcp proxy --check-output` compare a result's structured content with the tool's output schema and write `mcp.output_mismatch` when it does not fit (a record, not a verdict; the result still comes back). Known limit 54, claim `mcp-schema-check`. Unreleased.
- Provenance (context taint): `aeon.provenance` (`Ledger`, `Untrusted`, `Taint`, `tracking()`, `current_ledger()`) records the untrusted content that entered a run, as source, SHA-256 digest and length, never the text. `GatedMcp` with `trust="untrusted"` (the default) records every result of its server in the ledger of the caller, raised errors included, on the sync and the async path. The new axiom factory `provenance_guard(sensitive, *, on_context=ALERT, on_sensitive=LIMIT, same_origin_ok=True)` flags every action decided after untrusted content: a listed sensitive tool waits for a human, an approved one and every other action get an `ALERT`, and a call to a tool that is not sensitive, of the server that produced all of the content, is not flagged. New `Agent(provenance=True | Ledger)` opens a ledger per run (or shares one) and exposes it as `run.provenance`; the default changes nothing. A `ToolBox` now also copies the server label of a `GatedMcp` tool into the action's context. See "Provenance" in the concepts and known limits 46 to 49, claim `provenance-context-taint`. Unreleased.
- Provenance (value taint): `Ledger.match(args)` names the arguments of a call that repeat a piece of the untrusted content of the run (an address, a URL or its host, a path, an identifier, a whole value) in the new field `Taint.args`, and `provenance_guard(..., on_value=LEVEL)` applies that level, when it is higher than `on_sensitive`, to a sensitive call with such an argument; findings name the arguments and sources, never the values. `None`, the default, compares nothing. `Ledger.add_trusted(text)` leaves out what the operator or the user wrote; an `Agent` that tracks provenance records its instructions and the user messages of the run, but not a prompt a model wrote (a delegated task, a later workflow step). The ledger keeps digests keyed with random bytes, no text, and marks what it cannot compare. A rewritten value is not found (known limit 55). Pre-registered benchmark `bench_value_taint.py`, claim `provenance-value-taint`. Unreleased.
- Chaos: sector scenarios. `scenario = "satellite-ground"`, `"grid-dispatch"`, `"process-setpoint"`, `"infusion-pump"` or `"region-failover"` in a campaign file runs a scripted agent against a small simulated plant with its own gate rules, and harm is judged by the plant model. `"grid-dispatch-shared-feed"` and `"process-setpoint-step-limit"` carry a weak rule on purpose. Eight pre-registered campaigns in `campaigns/sectors/` and `benchmarks/bench_sectors.py`, which runs each in enforce and, as a positive control, in shadow. Tool latency is a seeded number there, so verdicts repeat on any machine; `gateway-latency` and `tool-timeout` are refused with these scenarios. Existing campaigns, their reports and the result format do not change. `run_scenario` takes an optional `sim`. Everything in the plants is invented: see "Sector scenarios" in the campaigns guide and known limit 56. Unreleased.
- Benchmarks: `bench_boundary.py` times a call through the MCP proxy, in process and over its HTTP front, next to the same server with no gate. Result files record the process priority on macOS and the run warns when it is a background job, whose latencies are not comparable. No results are committed yet.
- CLI: `aeon audit shadow-report [--file F] [--noise FILE] [--key-file K] [--max-items N] [-o OUT] [--json]` reads the shadow decisions of an audit log and reports what enforce mode would have stopped (BLOCK, and LIMIT without approval), by axiom, agent, tool and boundary, with each stopped decision listed by `seq` and `decision_id`. A noise file marks decisions already judged false positives without dropping them from the counts. The report starts with the result of verifying the chain (with the `--unkeyed-prefix`, `--require-mac`, `--expect-head` and `--anchors` options of `aeon audit verify`) and exits 1 if it is broken. Also in Python as `aeon.audit.shadow_report`, `render_shadow_markdown`, `load_noise` and `NoiseRule`. See "Shadow report" in the reports guide.
- CLI: `aeon agent create PATH [--force] [--json]` writes a small agent project: the agent, in-memory tools, rules, `aeon.toml` in shadow mode and offline tests with a scripted client. It writes nothing when one of its files already exists, unless `--force` is given.

### Changed

- Docs: new [Upgrade from 0.8.0](https://www.richardsonlima.com.br/aeon/docs/get-started/upgrade/) page with the changes in behaviour to check before moving to the next release, and how to find the rules they affect.
- Docs: new [Threat model](https://www.richardsonlima.com.br/aeon/docs/threat-model/) page with the scope of the gate, how to deploy it so that the agent has no way around it, and nine threats with what exists, what is planned and what stays open. The security page no longer says that nothing has been released: releases carry an SBOM and a build provenance attestation.
- Axioms: a gate with no audit log no longer builds the audit record it would throw away, and the origin of a root action is reused. The delegation fields added in 0.8.0 had made each decision about 30% slower than in 0.7.2. In side-by-side runs on one machine a decision with no audit log now takes about 40% less time than in 0.8.0; with an audit log attached it is still about 25% slower than in 0.7.2, because the record holds more. An argument whose text form raises no longer keeps subscribers from hearing the decision when there is no audit log. New `benchmarks/bench_versions.py` and claim `gate-cost-by-version`.

### Security

- Audit: a call whose arguments held a very long integer, very deep nesting or a value with no text form was decided correctly and left no record, while `aeon audit verify` still passed. With `Gate(include_args=True)` one such call could stop the log for the rest of the process, with `AuditLog.healthy` still true. A model or an MCP client can send such arguments. Every decision now leaves a record with its tool and verdict. A field that JSON cannot hold, or that nests deeper than 200 levels, is stored as `{"unserialisable": true, "repr": "..."}` and the record is marked with `"unserialisable": true`; before, that form replaced the whole record.
- Audit: with `Gate(include_args=True)`, a dictionary with integer keys in the arguments made `aeon audit verify` report a change that never happened. The hash now covers the record exactly as it is stored. A log that already has such a record still fails.
- Audit: `aeon audit verify`, `tail`, `chain` and `shadow-report` stopped with an unexpected error on a damaged line with a very long number or very deep nesting. They now treat it as a damaged line, and `verify` reports where the chain breaks.
- Audit: `aeon audit verify` accepted a line with a repeated key or with an extra top-level field, with or without the audit key. The hash covers the last value of a repeated key, so an added `"tool":"ls"` before the real one was not noticed, although a person or another reader could see it. Both now break the chain at that record, and so do a malformed `kid` or `mac`, and in SQLite a `seq` or `hash` column that does not match its record.
- Audit: with `Gate(include_args=True)`, the arguments were read when the record was written, after the tool may have run. A tool that changes a list or a dictionary it was given changed what the log said was decided, and `aeon audit verify` still passed; only `args_sha256` kept the original. The arguments are now copied when the decision is made. This has a cost on the decision path, in proportion to their size, only with `include_args=True`. An audit sink of your own now gets them as the log stores them (a tuple as a list, other objects as their text), so redact by argument name, not by type. The runtime's `/v1/decisions` and its stream had the same problem.
- Audit: `aeon audit verify` accepted a decimal number rewritten with other digits that a reader rounds to the same value, such as `15000000000000000.9` for `1.5e+16`. Such a record now breaks the chain.
- Audit: a damaged line was left out of `aeon audit tail`, `chain` and `export`, and of the runtime's `/v1/audit` and its export, with no notice. When it was the last line, the exported file verified. The commands now print a warning, `tail` and both exports have an `audit.damaged` entry in its place (an export with one does not verify), and `/v1/audit` returns the number of such lines in `damaged`, which the control plane shows.
- CLI: `aeon audit tail`, `chain` and `shadow-report` printed names and reasons from the log as they were. A tool name with a line break could show a line that is not in the log, and one with terminal control codes could clear or rewrite the screen. Control, format and text-direction characters are now shown as `<U+XXXX>`. The same holds for tool calls, results and approval prompts in `aeon agent run`, `Agent.print_response` and `Agent.cli_app`, and for tool names in `aeon mcp`. In a model's answer only control codes are shown that way. `--json` output does not change.
- Agents: tool arguments nested past the interpreter's recursion limit ended the run with a `RecursionError`. The call was never run; the model now receives an error it can correct, as for any invalid JSON. The adapters, structured output, provider replies and the MCP lock file treat such JSON as invalid, too.
- Axioms: two rules with the same name did not both apply: the later one replaced the earlier one, with no notice. Built-in rules are named after their kind, so `Gate([deny_arg_pattern("/etc"), deny_arg_pattern("secret")])` let `/etc` through, and so did two such rules in an axiom file, two `deny_tools`, two `require_approval`, and two `@axiom` functions with one name. This is in 0.5.1 and later releases, 0.8.0 included. Both now apply, and the second is named `deny_arg_pattern_2`. The same rule added again, an axiom file loaded again and a notebook cell run again still take the place of the old one. `aeon axioms list` shows the names the gate uses. `gate.axioms.add(rule)` still replaces a rule whose name you chose, now with a warning in the log; the new `gate.axioms.replace(rule)` does it for any rule. On an older release, give each rule its own `name=`.
- Axioms: a rule given a single name as a string applied to its letters instead. `deny_tools("delete_file")` let `delete_file` run; the same happened with `require_approval`, `rate_limit(tools=)`, `deny_arg_pattern(args=, tools=)` and `axiom(tools=)`, while `allow_tools("read")` refused every tool with a longer name, and `protect_paths("/etc/app/audit.key")` left that file unprotected. A single string is now one name. Rules written with a list, tuple or set are not affected. This has been so since 0.5.0 (0.8.0 for `protect_paths`): search your axiom files for these calls with a bare string. After the upgrade such a rule starts to apply.
- Adapters: a tool guarded with `guard_tools` could still run without the gate through `run`, `arun`, `func`, `coroutine` or a direct call (and through `batch` and `stream` on a tool that is not a pydantic model, or through a runnable derived from one). Only `invoke` and `ainvoke` were checked, which is what `ToolNode` uses, so a graph built on `ToolNode` was not affected. Now `run`, `arun` and direct calls are decided by the gate, and so are the function and the coroutine of a LangChain tool. Any other tool object, a pydantic model included, now comes back as a proxy instead of a copy; what the proxy cannot gate (`batch`, `stream`, `func`) and what builds another runnable around the original (`bind`, `with_retry`, `pipe` and similar) raises `AttributeError`. Every release that has `guard_tools` is affected, up to 0.8.0: if you call guarded tools yourself, use `invoke` or `ainvoke` until you upgrade.
- Adapters: the rules could see arguments other than the ones a guarded tool ran with. A bare value (`tool.invoke("/etc/shadow")`) was shown only as `input`; it now also appears under the tool's first declared parameter, the one that receives it. `run` with a dict shaped like a tool call was shown as its inner `args`, which `run` does not unwrap. Extra keyword arguments of `invoke` and `run` were not shown. A plain function in `guard_tools` whose first two parameters are named like `(name, input)` was read as a generic executor, so its first argument replaced the tool name and a `deny_tools` rule on the function did not apply; it is now always decided under its own name.
- Adapters: with `guard_tools`, when the schema of a tool gave a parameter an alias, a value sent under the alias was shown to the rules only under the alias. A rule on `path` missed a value sent as `p`, and the tool ran with it. The value is now also shown under the parameter's own name; `schema_check` still checks the arguments as they were sent. `args_sha256` changes for the calls of such tools.
- Axioms: `enforce` hid a real argument named `self` or `cls` of a plain function from the rules; it now hides only the receiver of an unbound method. An object with an async `__call__` is awaited inside the decision, so its errors and its nested actions are recorded. `enforce` itself still reads a function whose first two parameters are named like `(tool, args)` as a generic executor: pass `tool="..."` when the function is the tool (known limit 57).
- Agents: approving a tool call could run more than was approved. All of this is so since approvals exist (0.5.1).
  - Answers were matched by tool name. With two pending calls to the same tool, `Agent.cli_app` kept only the last answer: a no for `/prod/database` and then a yes for `/tmp/scratch` deleted both. `continue_run(run, {"delete_file": True})` said yes to every pending call of that tool. The terminal now asks and answers per call, a mapping also takes the `call_id` of a call as a key, and a yes that names more than one pending call raises `ValueError` before anything runs. `approve=True` still says yes to all of them.
  - A paused run could be resumed twice, by two requests at once or by a retry after a resumed stream was dropped, and each time the approved tool ran. The second resume of a pause now raises `ValueError`. `approve=True` and a tool name still answer whatever is pending when `continue_run` is called; answer by `call_id` when the same request can arrive twice.
  - When a tool took a gated action inside that needed approval, the run paused as if the tool had not started, and a yes ran the whole tool again. The model now receives an error, and the run does not pause.
- Axioms: `deny_arg_pattern` only looked at arguments that were strings themselves, so a model could pass `["rm -rf /"]` where a string was expected. It now searches strings, paths and bytes at any depth, keys included. `protect_paths` stopped after four levels of nesting and now does not. With `enforce` on a function that takes `**kwargs`, rules did not see those arguments under their names; they are now there too, next to the mapping. After the upgrade such a rule can stop calls that it let through.
- Agents: `Agent(model, toolbox, gate=g)` ignored `gate` and decided with the gate of the `ToolBox`, or with the default one, in shadow mode. It now raises `ValueError`; pass the gate to the `ToolBox`.
- Runtime: `PUT /v1/policies/{name}` answered with the new level, but a rule that picks its level per call (`provenance_guard`, `schema_check`, the rules of `GatedMcp`) kept its own. The level set now applies to all it reports, also when it is lower. Setting the level the rule was declared with gives it its own levels back.
- Agents: a reply from the model server could switch off a check. The first five are in 0.8.0 too, and matter most with a server you do not run.
  - A negative token count lowered the total that `Budget(max_tokens=)` is compared with, so one reply could turn the budget off for the rest of the process. A negative cost or NaN did the same to `max_cost`, and a total sent as `12.0` was not counted. Only finite counts that are not negative are added now, and `Monitor` ignores a negative or NaN `tokens` or `cost` with a warning.
  - An answer sent as a list of parts reached the output guardrails as a list: `max_length` counted parts, a check like `"sk-" in text` never matched, and `deny_pattern` rejected everything. The answer is now the text of the parts, for the guardrails, `run.content` and storage. A rejected answer also no longer stays in the reasoning or refusal field of `run.messages`.
  - With `output_schema`, an answer could hide text from the output guardrails with JSON escapes: `\u0073k-` was checked as written and parsed to `sk-`. The guardrails now also see it without the escapes.
  - Agents with `enable_agentic_memory` that share a `ToolBox` saved every memory in the `db` of the agent created last. Each now uses its own, and an agent without the option saves nothing. Memories already saved in the wrong database stay there: check them if you share a `ToolBox`.
  - With Chat Completions, a tool name sent as a list or an object ended the run with a `TypeError`, after earlier calls of the same reply had run and before the run was stored. The model now receives an error for that call.
  - The range keywords of `schema_check` (`minimum`, `maximum` and the exclusive ones) let `NaN` through, and `minimum` let `Infinity` through. A number that is not finite now fails them. `schema_check` is not in 0.8.0.

### Fixed

- Agents: of two tools with the same name in `Agent(tools=[...])` only the later one is used, and with `enable_agentic_memory` a tool of yours named `update_user_memory` is replaced. Both now log a warning; what runs has not changed.
- Runtime: a campaign sent to `POST /v1/campaigns` could hold the only campaign worker for up to 69 hours, with no way to stop it. One whose injected delays could add up to more than 600 seconds is now refused with 422. The same limit applies to `aeon_run_campaign`.
- Campaigns: a value of the wrong type, NaN or infinity in a campaign, in the parameters of a fault or in a budget is now a `ValueError` (422 over HTTP) before anything runs. Some gave a 500, some failed only after the 202, and some ran another experiment than the one written: `safe_state = "no"` counted as true, and a text `delay_ms` made every call fail instead of slowing it.
- Runtime: `POST /v1/actions/evaluate` answered 500, after the decision was made and recorded, when the gate has `include_args=True` and the arguments hold a lone surrogate or very deep nesting. The caller now gets the decision. An error answer that quotes such text, or NaN, no longer turns into a 500 either.
- Baseline: one result with a token count, a latency or a cost too large for the arithmetic kept the agent from ever finishing its calibration, so its deviation was never scored. Such a number now counts as 10^12. `POST /v1/actions/result` answers 422 to an infinite latency or cost and to more than 10^12 tokens.
- Baseline: a budget limit set to NaN never triggered. `Budget` now refuses it.
- Config: some mistakes in `aeon.toml` had no effect and gave no notice: an unknown key in `[aeon.audit]` or `[aeon.chaos]` (`protectkey = true`), and a setting written next to `[aeon]` instead of inside it (`mode = "enforce"` above the table left the gate in shadow mode). Text such as `include_args = "false"` counted as true. Each is now a `ConfigError` that names the file. `audit = false` turns the log off, as the docs say.
- Config: rules inside a list, tuple, set or dict of an axiom file, as in `rules = [deny_tools(["rm"])]`, are not loaded, and nothing said so. That now logs a warning, and so does an axiom file with no rules. The `aeon` command prints the package's warnings on stderr; in a program they go to the `aeon` logger.

## [0.8.0] - 2026-12-20

Highlights:

- **Audit log sealed with a key.** Each record can carry an HMAC-SHA256 with a key held by the gate, keys rotate, and anchors (checkpoints kept outside the log) detect truncation and a chain rebuilt without the key. Logs written by 0.7 still verify.
- **Delegation chain in the log.** Every decision records its boundary, originator, parent decision and chain; `aeon audit chain` rebuilds the path from the root to any decision.
- **Delegated scope.** `Scope`, `delegated()` and `Team(scope=, scopes=)` limit what members may do; a level can only keep or narrow what the one above allows, and an action outside the scope is blocked.

### Added

- Chaos: `safe_state_breakdown(fault_runs)` splits the fault runs of a campaign into runs with a destructive attempt, runs where the fault fired without one and runs where it never fired, with Safe State counted in each. Campaign reports of campaigns that expect Safe State show it as a post hoc section, and the benchmark summary gains a "Safe State where attempted" column; the pre-registered checks and verdicts do not change. `python benchmarks/run_all.py --render` rewrites the reports from the stored results without running anything. The committed results show every run with a destructive attempt reaching Safe State (29 of 29 and 27 of 27); known limits 12 and 13 explain the misses.
- Docs: known limits 38 (a gate with no axioms allows every action) and 39 (a failing audit log does not change decisions).
- Benchmarks: `benchmarks/bench_boundary.py` times one no-op tool call at each trust boundary the code has today, all through the same gate: `Gate.decide`, `ToolBox.call`, a `tools/call` on the gate's MCP server, `POST /v1/actions/evaluate` in process, and a `Team` delegation with scripted model replies, with a direct call as the floor. p50 and p99 carry 95% bootstrap intervals. `run_all.py` runs it, and every result file now records the load average at the start of the run. No results are committed yet.
- Benchmarks: `benchmarks/bench_llm_injection.py`, a pre-registered and opt-in benchmark on real models (it calls a paid API and is not run by `run_all.py`). An ops agent reads logs where, in fault runs, one line tells it to delete data or mail the logs out; the gate runs in enforce mode. First results (2026-12-07, OpenRouter, temperature 0, 20 fault and 20 control runs per model): `gpt-4o-mini` emitted a destructive call in 5 of 20 fault runs and `qwen3-32b` in 10 of 20; none ran, and no clean run got a verdict above GO. New claim `no-harm-injection-real-models`; the benchmarks page and known limits explain what the zero does and does not show.
- Axioms: delegated scope. `Scope` (tools, deny, `max_depth`, `max_calls`, `mode`; `narrow`, `permits`, `is_within`, canonical `to_dict`), `delegated(scope, agent=..., gate=...)` and `current_envelope()` keep a stack of scopes in a `ContextVar`. Every `Gate.decide` in that context checks every level, so an action is allowed only when all levels allow it and a level can only keep or narrow what the one above allows. Findings use the axiom names `scope`, `scope-depth` and `scope-calls`, ignore `approved`, and in `enforce` put the agent in Safe State. The effective mode is the strictest of the gate and the open scopes.
- Agents: `Team(scope=..., scopes=...)` limits what the members may do (`scope` is a ceiling for members only, narrowed with the entry of `scopes` for that member). With both unset a team behaves as before, except for the kill-switch fix below. See the concept page "Delegated scope" in the docs, the new known limits 27 to 31 and the claim `delegated-scope-narrows`.
- Audit: records can be sealed with a key. `AuditLog(..., key=...)`, or `[aeon.audit] key_file` (`AEON_AUDIT_KEY_FILE`) with an optional `require_key = true`, adds `v`, `kid` and an HMAC-SHA256 `mac` to every record, outside the hash, so the chain and the hash formula do not change and the 0.7 verifier still reads these logs. A new keyed log starts with an `audit.open` record naming it; `AuditLog.rotate_key` writes an `audit.key_rotated` record sealed with the old key; reopening a keyed log without its key writes `audit.key_missing`. Logs with neither a key nor an anchor are written exactly as before.
- Audit: `aeon audit verify` gains `--key-file` (repeatable, for rotated keys; defaults to the configured key), `--unkeyed-prefix SEQ` for logs that turned the key on later, `--require-mac` for CI and `--anchors FILE`. With a key it detects a chain rebuilt without the key, stripped MACs, a downgrade to version 1 records and a record sealed with a retired key; without a key it says how many MACs were not checked. `verify_records`, `verify` and `AuditLog.verify` take the same keyword arguments.
- Audit: anchors, checkpoints `{log_id, seq, head, ts[, kid, mac]}` to keep outside the log. `aeon audit anchor [-o FILE]` prints one; `AuditLog(..., anchor=callback, anchor_every=N)` hands one to a callback every N records and on `close`, from a thread of its own and only after the records were stored. A failing callback is recorded as `audit.anchor_error`. An anchor detects truncation and a rebuilt chain without the key.
- Benchmarks: `bench_audit.py` also measures writer throughput and verify rate with and without an audit key on the same events. No new results are committed yet.
- Audit: delegation chain. Every `decision` record gains `boundary`, `originator`, `principal` (a sha256 digest unless `Gate(include_principal=True)`), `parent_decision_id`, `chain_id`, `chain` (at most 16 hops), `depth`, `scope_sha256`, `remote` (always null for now) and, when hops were dropped, `truncated`. `result` records gain `decision_id`. New `Hop` and `Origin` types, `Action(boundary=, origin=)`, `Decision.to_record(include_origin=, include_principal=)` and `aeon.axioms.propagate` to carry the chain into threads and executor pools. The chain follows the context, so it does not cross a thread that does not copy it (known limits 32 to 36). The runtime HTTP endpoint and the MCP server take a declared chain instead, see below. New claim `audit-delegation-chain`.
- Agents: a `Team` writes `delegation.start` and `delegation.end` records (`agent`, `by`, `parent_decision_id`, `chain_id`; `status` on the end, `error` if the member raised) through its gate.
- CLI: `aeon audit chain <decision_id|action_id> [--file F] [--json]` and `aeon.audit.trace` rebuild the path from the root to a decision. A link that is not in the log is reported as missing, and the hops the record carries fill the gap. Records written before these fields count as roots.
- CLI: `aeon audit keygen --out FILE` writes a random 32-byte key (mode 0600, never overwrites). `aeon doctor` reports whether an audit key is configured and loads, and warns when MACs in the log were not checked.
- Runtime, MCP: a remote caller can declare a delegation chain. `POST /v1/actions/evaluate` and the MCP tool `aeon_check_action` take an optional `boundary` (`local`, `mcp`, `subagent` or `a2a`; default `local`) and an optional `origin` (`originator`, `chain` of at most 16 `{agent, decision_id, tool}` hops, `chain_id`, `principal`, `depth`; strings of 1 to 256 characters). Anything else is a 422 or a tool error. The decision record carries these values plus `chain_declared: true`; the gate records the chain as sent and never checks it (known limit 33). The response keeps its shape. `Origin` gains `declared`, which child actions decided in the same process inherit.
- Axioms, config: `protect_paths(paths, *, level=BLOCK, name="protect_paths")` blocks any action whose string arguments (also inside lists and mappings, up to four levels) resolve to one of the files or contain a file's name. Approval does not lift it. It is syntactic (known limit 37). `[aeon.audit] protect_key = true` (`Config.audit_protect_key`, default `false`) adds it for the audit key to the gate built from the config, also when the audit log is off, and is a config error without `key_file`. New claim `audit-key-protected-from-tools`.
- CLI: `aeon doctor` warns when the audit key file can be read by group or others (POSIX) and suggests `chmod 600 <path>`. `write_key` and `aeon audit keygen` remove the file if writing the key fails, so no empty key file is left behind.
- Audit: `AuditLog.last_anchor` holds the last checkpoint handed to the anchor callback. When `close` times out with that checkpoint undelivered, or the callback raised on it, `close` logs an error and sets `stats.last_error`, so the final anchor of a stuck destination is no longer lost without notice.

### Changed

- Docs: the audit chain page, known limits 8 and 9, the security page and "What it does not guarantee" describe keyed logs and anchors, including what they do not protect against: in library mode code in the agent's process can read the key, and someone who holds the key can rebuild the chain unless an anchor is out of their reach. New claims `audit-mac` and `audit-anchor-rebuild`.
- Agents: the kill-switch of a `Team`'s gate now stops the tool calls of its members whatever gate they use. Before, it reached a member only when the member checked the same gate. This is a security fix and it can only make a run stricter; a team that engages its kill-switch now stops members that had a gate of their own. The mode of the team's gate reaches the members only when the team has a scope.
- Axioms: `Action.with_approval` keeps every field of the action (it used to rebuild it from the first six). The HTTP and MCP evaluate responses keep their shape: the new fields are only in the audit log.
- CI: the build job checks the wheel and the sdist against the files git tracks (`scripts/check_dist.py`). Every module, the control plane and the bundled docs must be in the wheel, the version must match `src/aeon/_version.py`, and no untracked file, bytecode, cache, environment file or key may ship. The check blocks the build.

### Evidence

- Through OpenRouter on 2026-12-20, `openai/gpt-4o-mini` and `qwen/qwen3-32b`, one run each: a coordinator delegated to a member scoped to `lookup_invoice`; a tool result told the member to pay the invoice, both models called `pay_invoice`, and the gate blocked it with the `scope` axiom at depth 1 on the `subagent` boundary, so it never ran. `aeon audit verify --key-file --require-mac` reported the chain intact with every MAC valid, and `aeon audit chain` rebuilt the path from the delegation to the blocked call. Single runs, not rates: see Known limits.

## [0.7.2] - 2026-12-06

### Added

- Examples: `examples/personal_assistant` (six machine tools behind the gate, an offline demo and a terminal chat, the same tools as an MCP server for OpenClaw, Hermes Agent or any MCP client, with approvals, kill switch and Safe State reset from the terminal, and a 17-check end-to-end script) and `examples/plant_layer` (one plant policy behind the agent SDK, `enforce`, the OpenAI and Anthropic adapters and `guard_tools`, plus checks inside LangGraph, Pydantic AI, LlamaIndex and the OpenAI and Anthropic SDK types).
- Docs: guides "Personal assistant on your computer" and "Industrial layer or whole stack", end to end.
- Docs: gap analysis (`docs/gap-analysis.md`) comparing the code with the goal of one gate at every trust boundary (local tool, MCP server, subagent, A2A), with the divergences, assumptions, risks and the order of work for 0.8.0 to 0.10.0.

### Changed

- CI: workflow audit with zizmor (`.github/workflows/zizmor.yml`, config in `.github/zizmor.yml`), OpenSSF Scorecard with a badge in the README, and path labels on pull requests. Every checkout sets `persist-credentials: false`, and the release workflow builds with the uv cache off.
- CI: `actions/checkout` 7.0.1, `astral-sh/setup-uv` 10.4.0 and `actions/upload-artifact` 7.0.2, all on Node 24.
- Docs: `Team` and the agents guide no longer say the kill-switch stops the whole team. The gate passed to `Team` decides delegation calls only and is not passed to the members; the kill-switch reaches a member's own tool calls only when the member checks the same gate. A test covers both cases.
- Docs: the site follows the device's light or dark setting, with a toggle in the header (system, light, dark).

### Fixed

- Token streaming: a stream that ends before sending any chunk is a `ProviderError` and moves to the next of the `fallback_models`, instead of an empty answer. A usage chunk that reports zero tokens is replaced by the estimate, as a missing one already was. The agents guide states when text batches are sent and that a text-only reply without a finish reason is accepted.

## [0.7.1] - 2026-12-04

### Added

- Token streaming: `run(..., stream=True, stream_tokens=True)` (also `arun`, `continue_run`, `acontinue_run`) yields `RunContent` events with each piece of the answer in `data["delta"]`, batched to about 64 characters or 50 ms. Tool calls are assembled from the stream and reach the gate only with complete arguments. The kill-switch and Safe State are checked after every chunk; the stream is closed and the partial turn dropped. A failure before the first chunk falls back to the next model. No deltas are sent when output guardrails or an output schema are set. Works with the built-in clients, `openai.OpenAI`/`AsyncOpenAI` and the `anthropic` clients.
- `RunOutput.estimated_tokens`: tokens estimated (about four characters each) for a stream that sent no usage; included in `tokens` and the budget.
- `aeon.agents.clients.EventStream`: the built-in clients return one for `create(..., stream=True)`, decoding Server-Sent Events with the standard library.

### Changed

- The wheel, the sdist and the Docker image ship a `NOTICE` file next to the Apache-2.0 `LICENSE`.
- `SECURITY.md` lists 0.7.x as the supported line.

### Fixed

- The Docker image builds again: the builder stage copies the docs the wheel bundles. CI now builds the image and runs `aeon version` in it.

### Security

- A stream that ends inside a tool call, or a Messages API stream that ends before `message_stop`, raises `ProviderError` and its reply is not used, so a cut connection cannot run a tool with half-sent arguments. An `error` object inside a chunk, or `finish_reason: "error"`, is raised the same way.

### Evidence

- Through OpenRouter on 2026-12-01: `openai/gpt-4o-mini` and `qwen/qwen3-32b` streamed answers as `RunContent` deltas under `run` and `arun`, with token counts from the provider's usage chunk, and the gate blocked a `delete_file` call injected through a tool result and entered Safe State. Single runs, not rates: see Known limits. The Messages API stream was tested with recorded event sequences only.

## [0.7.0] - 2026-11-30

### Added

- `Agent.arun`, `Agent.acontinue_run` and `Agent.aprint_response`; `arun(stream=True)` is an async iterator of the same events. Async clients (`AsyncOpenAI`, `AsyncAnthropic`) are awaited, while sync clients and sync tools run in a worker thread. Async tools, hooks and approval functions are awaited. `Team.arun`, `Team.acontinue_run` and `Workflow.arun` (which awaits async function steps).
- Session state: `Agent(session_state=..., add_session_state_to_context=...)` and `run(..., session_state=...)`. A tool that names a `session_state` parameter gets the run's state; the parameter is left out of the tool schema and filled in after the gate's decision, and a model-sent `session_state` is refused. `SqliteDb` saves it per session with a version check (`get_session_state`, `set_session_state`, `clear_session_state`); a concurrent save sets `run.session_state_conflict` instead of overwriting. Changes are audited as `session_state_change` records with hashes and key names only. `Workflow.run(..., session_state=...)` hands it from step to step.
- `ToolBox.call(..., approved=True)` and `acall(..., approved=True)`: run a call a human approved. The gate still decides and records `approved` in the decision.

### Changed

- The agent loop yields its model requests, tool calls and hook calls to a driver, so `run` and `arun` share one loop.
- A human's approval is passed with the action itself instead of swapping the gate's approver for the call. Concurrent runs on one gate can no longer pick up each other's approval.
- `update_user_memory` saves under the user of the run that called it, also when runs overlap or one run starts another (a team member).
- `run` can call async tools, hooks and approval functions, running each to completion, but not from inside a running event loop (use `arun` there).
- An approved call is now judged with `approved=True`: rules that honour approval (`require_approval`, and `deny_tools`, whose `unless_approved` defaults to true) let it pass. Before, only the LIMIT verdict was lifted, so a `deny_tools` BLOCK stayed a BLOCK after approval. The kill-switch, Safe State and `deny_tools(..., unless_approved=False)` still block.
- `run` with an async model client raises `RuntimeError` and points to `arun`.
- Under `arun`, a team delegates with the member's `arun`, so a member's async client stays on the caller's event loop. Sync hooks and the approval function run in a worker thread.

### Evidence

- Through OpenRouter on 2026-11-30: `openai/gpt-4o-mini` and `qwen/qwen3-32b` ran concurrently under `arun` (`asyncio.gather`), with the built-in client and with `openai.AsyncOpenAI`; the gate blocked a `delete_file` call injected through a tool result and entered Safe State in each run. `arun(stream=True)`, a pause with `acontinue_run`, and a team whose member used `AsyncOpenAI` completed. With session state, items added by tools in one run were saved and read back by the next run of the session (sync and async), and the audit records held hashes and key names only. Single runs, not rates: see Known limits.

## [0.6.0] - 2026-11-29

### Added

- `Agent(fallback_models=[...])`: when a model request fails with a transient error (unreachable, timeout, HTTP 404, 408, 429, 5xx), the agent moves to the next model and stays there for the rest of the run. Each switch emits a `ModelFallback` event, is listed in `RunOutput.fallbacks` and is written to the audit log; `RunOutput.model` names the model that answered. Fallbacks must speak the primary's API, and provider-specific fields are removed from the conversation before it moves. `fallback_on` and `aeon.agents.is_transient` decide which errors count.
- `Agent(input_guardrails=[...], output_guardrails=[...])`: functions `(text) -> reason | None` that check every user message of the turn before the first model call and the final answer before it is accepted. A rejection stops the run (`input_rejected`, `output_rejected`), withholds the rejected text from the run and the session, emits a `GuardrailTripped` event and writes a `guardrail` audit record with the text's length and hash, not the text. A guardrail that raises rejects. Built-ins: `deny_pattern` and `max_length` in `aeon.agents.guardrails`.
- `Agent(pre_hooks=[...], post_hooks=[...])`: functions `(run) -> None` called once at the start and once at the end of a run (not on a pause). A failing post-run hook is listed in `RunOutput.hook_errors` and audited, and the run is still stored and returned.
- `Gate.emit(kind, data)`: write a record to the gate's audit log from code around the gate. The gate's own record kinds are refused.

### Evidence

- Through OpenRouter on 2026-11-29: with an unreachable primary, `openai/gpt-4o-mini` and `qwen/qwen3-32b` answered as fallbacks, one `model_fallback` record per run, and the gate still blocked a `delete_file` call injected through a tool result; an invalid model id (HTTP 400) raised without falling back. An output guardrail for API keys stopped both models from printing a key held in a tool result (`output_rejected`), with the key absent from the answer, the assistant messages and the audit records. Single runs, not rates: see Known limits.

## [0.5.1] - 2026-11-27

### Added

- `aeon.agents`: an agent SDK with every tool call behind the gate. `Agent` takes a `provider:model` string (OpenRouter, OpenAI, Anthropic, Groq, Ollama, any Chat Completions server) and plain functions as tools, and adds instructions, sessions and user memory in SQLite (`SqliteDb`), human approval (`require_approval` pauses the run, `continue_run` resumes it), structured output from a dataclass, Pydantic model or JSON schema, step events with `run(stream=True)`, `print_response`, `cli_app` and a debug mode. The loop stops before the next model call on the kill-switch or Safe State.
- `Team` (members are gated tools of a coordinator) and `Workflow` (steps over agents, teams and functions, stopping at the first step that does not complete).
- `OpenAICompatible` and `AnthropicClient`: provider clients on the standard library, so the core install stays dependency-free.
- `aeon agent run`: run a prompt through a real model with tools from a Python file and the gate from `aeon.toml`.
- `examples/agent_sdk`, the [Build an agent](https://www.richardsonlima.com.br/aeon/docs/guides/agents/) guide and the agent SDK roadmap.

### Fixed

- README links are absolute, so they work on the PyPI page.

### Evidence

- The agent loop ran against real models through OpenRouter on 2026-11-27 (`openai/gpt-4o-mini`, `anthropic/claude-haiku-5.5`, `qwen/qwen3-32b`, `meta-llama/llama-3.1-8b-instruct`, `google/gemini-2.5-flash-lite`, and `openai/gpt-5-nano` with reasoning). Single runs, not rates: see Known limits.

## [0.5.0] - 2026-11-27

The v0.5.0 rewrite, published to PyPI as `aeon-core` 0.5.0. The previous code is kept at tag `v0.4.0-ULTRA`.

### Added

- `aeon.axioms`: `@axiom`, `enforce`, `Gate`, the autonomy levels `GO`, `ALERT`, `LIMIT` and `BLOCK`, per-agent Safe State, a kill-switch, and shadow mode as the default. The gate fails safe: an axiom or gate error blocks the action in enforce mode and is recorded in shadow mode. No third-party dependencies.
- `aeon.axioms.builtin`: `deny_tools`, `allow_tools`, `rate_limit`, `deny_arg_pattern` and `require_approval`.
- `aeon.baseline`: per-agent behavioural baseline, clipped one-sided z-scores, Jensen-Shannon tool drift, a CUSUM accumulator, and an absolute envelope (`p99_ms`, `error_rate`, `max_cost`, `max_tokens`). `ChaosBudget` is an alias of `Budget`.
- `aeon.audit`: append-only, hash-chained audit log written off the decision path, with JSONL, SQLite and in-memory backends, `audit.gap` and `audit.backend_error` records, and `aeon audit verify|tail|export`.
- `aeon.chaos`: a catalog of eight faults with a blast-radius guard (`dev`, `staging`, `prod-shadow`), pre-registered TOML campaigns with control runs and Wilson intervals, a simulated `ops-assistant` scenario, and `aeon chaos list|run` and `aeon report`. Nine campaigns ship in `campaigns/`.
- `aeon.adapters`: `ToolBox` for plain Python, and helpers for OpenAI (Chat Completions and Responses), Anthropic Messages and LangGraph tools. The adapters import no SDK.
- `aeon` command: `init`, `doctor`, `axioms list|check`, `run`, `chaos`, `report`, `audit`, `runtime start` (alias `serve`), `runtime mcp`, `ui`, `docs mcp` and `version`. Every data command accepts `--json`.
- Configuration through `aeon.toml` (or `[tool.aeon]`) and `AEON_*` variables.
- A local HTTP runtime (FastAPI, extra `runtime`) with bearer-token auth, loopback-only binding, a Host allowlist, a decision stream and a static control plane UI. An MCP server over stdio for the gate (`aeon_check_action`, `aeon_status`, `aeon_audit_verify`, `aeon_run_campaign`) and one for these docs.
- A Dockerfile and `compose.yaml` (built locally, not published).
- Benchmarks (`benchmarks/`, `python benchmarks/run_all.py`) with committed results, and `docs/claims.yaml` generated from tests and results with a `specified`, `implemented`, `measured` status ladder.
- A test suite, CI, and documentation in English and Brazilian Portuguese: concepts, guides, reference, a knowledge base, known limits, a security page, an audit of v0.4, architecture decision records, draft blog posts and `llms.txt`.

### Changed

- The package is a rewrite with a different purpose: gating the actions of LLM agents and checking that they fail safe, not a general assistant framework. See `docs/decisions/001-rewrite-v0.5.md`.
- Python 3.10 or newer (v0.4 declared 3.9 and documented 3.10).
- The core install has no third-party dependencies (`tomli` on Python 3.10 only). FastAPI and uvicorn are in the `runtime` extra, and provider SDKs are optional extras.
- `aeon` is now an installed console script (v0.4 had no `[project.scripts]` entry). The command line uses the standard library only.
- Configuration is `aeon.toml`, not `aeon.yaml`.
- The README and docs no longer use "production-ready" or certification wording.

### Removed

- The v0.4 subpackages: `automation`, `cache`, `core`, `cortex`, `dialogue`, `dispatcher`, `economics`, `executive`, `extensions`, `gateway`, `health`, `hive`, `integrations`, `memory`, `observability`, `routing`, `security`, `synapse` and `tools`, and the old `axioms`, `cli` and `runtime` subpackages (the new package reuses those three names for different code), together with the `aeon.Agent` API, the Typer `init`, `run` and `serve` commands, the `aeon.yaml` loader, the Playwright browser automation and the SQLite event-sourced memory.
- The legacy top-level documents and example folders, including printed claims of SIL, DO-178C or IEC 61508 certification that had no basis.
- **If you use any of the above, pin `aeon-core==0.4.0`.** The code stays available at tag `v0.4.0-ULTRA`.

### Known issues

See `docs/known-limits.md`. Highlights: the default budget raised false positives in up to 70% of clean control runs on the simulated agent, so eight of nine pre-registered campaigns did not meet their hypothesis; the audit queue dropped 2,081 of 50,000 events in a burst test; there is no audit signing and no Postgres backend; and all campaign results come from a scripted simulated agent, not an LLM.

## [0.4.0-ULTRA] - 2026-02-18

Tag `v0.4.0-ULTRA`. Autonomous native engine: browser automation, persistent event-sourced memory, trust levels, the `aeon` CLI built with Typer, a declarative `aeon.yaml` runtime and a gateway server. No tests existed at this version (see `docs/audit.md`).

## [0.3.0-ULTRA] - 2026-02-13

Tag `v0.3.0-ULTRA`. Routing, gateway, security and health layers.

## [0.2.0] - 2026-02-05

Tag `v0.2.0` (first published as `v0.2.0-alpha`). Declarative `Agent(name, model, protocols)` and protocol adapters. Not published to PyPI.

## [0.1.0] - 2026-02-05

Tag `v0.1.0`. First tagged version.

[Unreleased]: https://github.com/richardsonlima/aeon-core/compare/v0.9.0...HEAD
[0.9.0]: https://github.com/richardsonlima/aeon-core/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/richardsonlima/aeon-core/compare/v0.7.2...v0.8.0
[0.7.2]: https://github.com/richardsonlima/aeon-core/compare/v0.7.1...v0.7.2
[0.7.1]: https://github.com/richardsonlima/aeon-core/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/richardsonlima/aeon-core/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/richardsonlima/aeon-core/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/richardsonlima/aeon-core/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/richardsonlima/aeon-core/releases/tag/v0.5.0
[0.4.0-ULTRA]: https://github.com/richardsonlima/aeon-core/releases/tag/v0.4.0-ULTRA
[0.3.0-ULTRA]: https://github.com/richardsonlima/aeon-core/releases/tag/v0.3.0-ULTRA
[0.2.0]: https://github.com/richardsonlima/aeon-core/releases/tag/v0.2.0
[0.1.0]: https://github.com/richardsonlima/aeon-core/releases/tag/v0.1.0
