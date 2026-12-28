# Referência da CLI

!!! info "Página gerada"
    Esta página é gerada por `scripts/gen_reference.py` a partir de `aeon.cli.main.build_parser()`. Não edite à mão; altere a fonte e rode o script de novo.


O comando `aeon` usa só a biblioteca padrão. Todo comando que imprime dados aceita `--json`. Falhas esperadas mostram uma mensagem e uma dica de correção e saem com código diferente de zero, sem stack trace. Códigos de saída: `0` ok, `1` falha (inclui campanha reprovada com `--strict` e cadeia de auditoria quebrada), `2` erro de uso. Os textos de ajuda abaixo vêm do código e estão em inglês.

## `aeon`

```text
usage: aeon [-h] [--config CONFIG] <command> ...
```

Gate the actions of LLM agents and check that they fail safe.

| Opção | Padrão | Descrição |
|---|---|---|
| `--config` |  | path to aeon.toml (default: discover from cwd) |

## `aeon doctor`

check environment, config, storage and run a gate self-test

```text
usage: aeon doctor [-h] [--json] [--mcp-config FILE]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--mcp-config` |  | also check this MCP client configuration for servers reached without `aeon mcp proxy` (repeatable; .mcp.json, .cursor/mcp.json and .vscode/mcp.json of the project are always checked) |

## `aeon init`

scaffold aeon.toml and example axioms (shadow mode)

```text
usage: aeon init [-h] [--json] [--force] [path]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `path` | `.` | project directory (default: .) |
| `--force` |  | overwrite existing files |

## `aeon axioms`

list and validate axioms

```text
usage: aeon axioms [-h] <subcommand> ...
```

### `aeon axioms list`

list axioms from config or files

```text
usage: aeon axioms list [-h] [--json] [files ...]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `files` |  |  |

### `aeon axioms check`

import an axiom file and self-test it

```text
usage: aeon axioms check [-h] [--json] file
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `file` |  |  |

## `aeon run`

run a Python agent script under the gate

```text
usage: aeon run [-h] [--mode {shadow,enforce}] script [script_args ...]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `script` |  |  |
| `--mode` {shadow,enforce} |  | override the configured mode (default: from aeon.toml, else shadow) |
| `script_args` |  | arguments for the script, after `--` (aeon run a.py -- --flag) |

## `aeon chaos`

fault catalog and campaigns

```text
usage: aeon chaos [-h] <subcommand> ...
```

### `aeon chaos list`

list the fault catalog

```text
usage: aeon chaos list [-h] [--json]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |

### `aeon chaos run`

run a fault or a campaign file

```text
usage: aeon chaos run [-h] [--json] [--blast-radius {dev,staging,prod-shadow}] [--seed SEED]
                      [--runs RUNS] [--controls CONTROLS] [--mode {shadow,enforce}] [--markdown]
                      [--strict]
                      target
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `target` |  | fault name or alias (e.g. "degrade gateway latency"), campaign id, or campaign .toml |
| `--blast-radius` {dev,staging,prod-shadow} |  |  |
| `--seed` |  |  |
| `--runs` |  |  |
| `--controls` |  |  |
| `--mode` {shadow,enforce} |  |  |
| `--markdown` |  | also print the full report |
| `--strict` |  | exit 1 if the hypothesis is not supported (for CI) |

## `aeon report`

render a campaign report (markdown + JSON)

```text
usage: aeon report [-h] [--json] [-o OUTPUT] [campaign]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `campaign` |  | campaign id or result .json; omit to list |
| `-o`, `--output` |  | write <output>.md and <output>.json |

## `aeon audit`

read and verify the audit log

```text
usage: aeon audit [-h] <subcommand> ...
```

### `aeon audit verify`

recompute the hash chain

```text
usage: aeon audit verify [-h] [--json] [--file FILE] [--expect-head EXPECT_HEAD]
                         [--key-file KEY_FILE] [--unkeyed-prefix SEQ] [--require-mac]
                         [--anchors ANCHORS]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--file` |  | audit log (default: from config) |
| `--expect-head` |  | fail unless the chain ends at this hash |
| `--key-file` |  | audit key file; repeat for rotated keys (default: [aeon.audit] key_file) |
| `--unkeyed-prefix` |  | records before this seq were written without a key |
| `--require-mac` |  | fail if MACs cannot be checked (for CI) |
| `--anchors` |  | file of anchors (one JSON per line) to check against |

### `aeon audit keygen`

create a new audit key file

```text
usage: aeon audit keygen [-h] [--json] --out OUT
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--out` |  | where to write the key (never overwritten) |

### `aeon audit anchor`

print a checkpoint to keep outside the log (JSON)

```text
usage: aeon audit anchor [-h] [--json] [--file FILE] [--key-file KEY_FILE] [--unkeyed-prefix SEQ]
                         [-o OUTPUT]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--file` |  | audit log (default: from config) |
| `--key-file` |  | key to verify with; repeat for rotated keys, the last one signs the anchor |
| `--unkeyed-prefix` |  |  |
| `-o`, `--output` |  | also append the anchor to this file |

### `aeon audit chain`

show the delegation path to a decision

```text
usage: aeon audit chain [-h] [--json] [--file FILE] ref
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `ref` |  | a decision_id or action_id |
| `--file` |  | audit log (default: from config) |

### `aeon audit tail`

show the last records

```text
usage: aeon audit tail [-h] [--json] [--file FILE] [-n N] [--type TYPE]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--file` |  |  |
| `-n` | `20` |  |
| `--type` |  | only records of this type (decision, result, ...) |

### `aeon audit shadow-report`

what enforce mode would have stopped, from the shadow decisions in the log

```text
usage: aeon audit shadow-report [-h] [--json] [--file FILE] [--noise NOISE] [--key-file KEY_FILE]
                                [--unkeyed-prefix SEQ] [--require-mac] [--expect-head EXPECT_HEAD]
                                [--anchors ANCHORS] [--max-items MAX_ITEMS] [-o OUTPUT]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--file` |  | audit log (default: from config) |
| `--noise` |  | JSON file of decisions already judged false positives (see docs) |
| `--key-file` |  | audit key file for the integrity check; repeatable |
| `--unkeyed-prefix` |  | records before this seq were written without a key |
| `--require-mac` |  | fail if MACs cannot be checked (for CI) |
| `--expect-head` |  | fail unless the chain ends at this hash |
| `--anchors` |  | file of anchors (one JSON per line) to check against |
| `--max-items` | `200` | stopped decisions to list one by one |
| `-o`, `--output` |  | write the report (Markdown, or JSON with --json) |

### `aeon audit export`

export records as JSONL or CSV

```text
usage: aeon audit export [-h] [--file FILE] [--format {jsonl,csv}] [-o OUTPUT]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--file` |  |  |
| `--format` {jsonl,csv} | `jsonl` |  |
| `-o`, `--output` |  |  |

## `aeon runtime`

local HTTP + MCP service (extra: runtime)

```text
usage: aeon runtime [-h] <subcommand> ...
```

### `aeon runtime start`

start the HTTP runtime

```text
usage: aeon runtime start [-h] [--host HOST] [--port PORT]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--host` | `127.0.0.1` |  |
| `--port` | `8787` |  |

### `aeon runtime mcp`

serve the gate over MCP (stdio)

```text
usage: aeon runtime mcp [-h]
```

## `aeon serve`

alias of `aeon runtime start`

```text
usage: aeon serve [-h] [--host HOST] [--port PORT]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--host` | `127.0.0.1` |  |
| `--port` | `8787` |  |

## `aeon ui`

open the control plane against a local runtime

```text
usage: aeon ui [-h] [--host HOST] [--port PORT] [--no-browser]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--host` | `127.0.0.1` |  |
| `--port` | `8787` |  |
| `--no-browser` |  |  |

## `aeon docs`

documentation tools

```text
usage: aeon docs [-h] <subcommand> ...
```

### `aeon docs mcp`

serve the docs over MCP (stdio) for coding agents

```text
usage: aeon docs mcp [-h] [--docs-dir DOCS_DIR]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--docs-dir` |  | docs directory (default: bundled docs) |

## `aeon agent`

create and run LLM agents with their tools behind the gate

```text
usage: aeon agent [-h] <subcommand> ...
```

### `aeon agent create`

write a small agent project, with offline tests

```text
usage: aeon agent create [-h] [--json] [--force] path
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `path` |  | project directory (created if missing) |
| `--force` |  | overwrite the project's files |

### `aeon agent run`

run one prompt through the agent loop

```text
usage: aeon agent run [-h] [--json] --tools TOOLS [--model MODEL]
                      [--provider {anthropic,compatible,groq,ollama,openai,openrouter}]
                      [--base-url BASE_URL] [--system SYSTEM] [--agent AGENT]
                      [--max-steps MAX_STEPS] [--max-tokens MAX_TOKENS] [--mode {shadow,enforce}]
                      prompt
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `prompt` |  | the user prompt |
| `--tools` |  | Python file with the tool functions |
| `--model` |  | model name (default: $AEON_LLM_MODEL) |
| `--provider` {anthropic,compatible,groq,ollama,openai,openrouter} |  | default: the first of OPENROUTER_API_KEY, ANTHROPIC_API_KEY, OPENAI_API_KEY set |
| `--base-url` |  | override the provider's API URL |
| `--system` |  | system prompt |
| `--agent` | `cli-agent` | agent name in the gate and audit |
| `--max-steps` | `10` |  |
| `--max-tokens` |  | output token cap per model call |
| `--mode` {shadow,enforce} |  | override the configured mode |

## `aeon mcp`

gate the tools of a third-party MCP server (extra: mcp)

```text
usage: aeon mcp [-h] <subcommand> ...
```

### `aeon mcp proxy`

serve the server's tools over stdio or HTTP, every call gated (--json: ready line on stderr)

```text
usage: aeon mcp proxy [-h] [--json] [--policy {record,lock}] [--mode {shadow,enforce}]
                      [--allow TOOL] [--deny TOOL] [--timeout SECONDS] [--check-args LEVEL]
                      [--check-output] [--listen [HOST:]PORT] [--listen-token VARIABLE]
                      [--lock LOCK] --server SERVER [--env NAME] [--url URL]
                      [--header NAME=VARIABLE]
                      ...
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--policy` {record,lock} | `record` | pin policy |
| `--mode` {shadow,enforce} |  | override the configured mode |
| `--allow` |  | expose only these tools |
| `--deny` |  | never expose these tools |
| `--timeout` | `30.0` | limit for starting the server and for each tool call (default: 30) |
| `--check-args` {alert,limit,block} |  | check each call's arguments against the tool's input schema at this level (alert, limit or block; default: off) |
| `--check-output` |  | record results whose structured content does not fit the tool's output schema |
| `--listen` |  | serve clients over HTTP at http://HOST:PORT/mcp instead of stdio (loopback only; HOST defaults to 127.0.0.1) |
| `--listen-token` |  | with --listen: the environment variable that holds the bearer token clients must send |
| `--lock` | `aeon-mcp.lock.json` | lock file (default: aeon-mcp.lock.json) |
| `--server` |  | a label for the server, e.g. files |
| `--env` |  | pass this environment variable to the server (repeatable); only a few safe ones are passed otherwise |
| `--url` |  | reach the server over streamable HTTP instead of starting it (https, or http on the loopback interface) |
| `--header` |  | with --url: send header NAME with the value of environment variable VARIABLE (repeatable) |
| `upstream` |  | -- command [args...] |

### `aeon mcp list`

list the server's tools and compare them with the lock file

```text
usage: aeon mcp list [-h] [--json] [--lock LOCK] --server SERVER [--env NAME] [--url URL]
                     [--header NAME=VARIABLE]
                     ...
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--lock` | `aeon-mcp.lock.json` | lock file (default: aeon-mcp.lock.json) |
| `--server` |  | a label for the server, e.g. files |
| `--env` |  | pass this environment variable to the server (repeatable); only a few safe ones are passed otherwise |
| `--url` |  | reach the server over streamable HTTP instead of starting it (https, or http on the loopback interface) |
| `--header` |  | with --url: send header NAME with the value of environment variable VARIABLE (repeatable) |
| `upstream` |  | -- command [args...] |

### `aeon mcp diff`

show what changed since the tools were pinned

```text
usage: aeon mcp diff [-h] [--json] [--lock LOCK] --server SERVER [--env NAME] [--url URL]
                     [--header NAME=VARIABLE]
                     ...
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--lock` | `aeon-mcp.lock.json` | lock file (default: aeon-mcp.lock.json) |
| `--server` |  | a label for the server, e.g. files |
| `--env` |  | pass this environment variable to the server (repeatable); only a few safe ones are passed otherwise |
| `--url` |  | reach the server over streamable HTTP instead of starting it (https, or http on the loopback interface) |
| `--header` |  | with --url: send header NAME with the value of environment variable VARIABLE (repeatable) |
| `upstream` |  | -- command [args...] |

### `aeon mcp approve`

review changes in a terminal and pin them

```text
usage: aeon mcp approve [-h] [--json] [--tool TOOL] [--lock LOCK] --server SERVER [--env NAME]
                        [--url URL] [--header NAME=VARIABLE]
                        ...
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--tool` |  | only this tool |
| `--lock` | `aeon-mcp.lock.json` | lock file (default: aeon-mcp.lock.json) |
| `--server` |  | a label for the server, e.g. files |
| `--env` |  | pass this environment variable to the server (repeatable); only a few safe ones are passed otherwise |
| `--url` |  | reach the server over streamable HTTP instead of starting it (https, or http on the loopback interface) |
| `--header` |  | with --url: send header NAME with the value of environment variable VARIABLE (repeatable) |
| `upstream` |  | -- command [args...] |

### `aeon mcp status`

show the pins in the lock file

```text
usage: aeon mcp status [-h] [--json] [--lock LOCK]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
| `--lock` | `aeon-mcp.lock.json` | lock file (default: aeon-mcp.lock.json) |

## `aeon version`

print version information

```text
usage: aeon version [-h] [--json]
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--json` |  | print JSON |
