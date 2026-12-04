# Personal assistant on your computer

A personal assistant that can read your files, run commands and browse the web is useful because it acts on your machine, and risky for the same reason: a prompt injection in a web page or a document, a bad skill or plain model error turns into an action with your privileges. Æon puts a deterministic gate between the assistant and the machine. Every tool call is decided by plain Python rules before it runs, risky calls wait for you, and every decision lands in a hash-chained audit log.

This guide is a complete walkthrough you can run end to end. It uses the example in [`examples/personal_assistant`](https://github.com/richardsonlima/aeon-core/tree/main/examples/personal_assistant) and works with aeon-core 0.7.1 from PyPI. There are two ways to use it:

| | Æon on its own | Æon in front of another assistant |
|---|---|---|
| What runs the conversation | `aeon.agents.Agent`, with a local or hosted model | OpenClaw, Hermes Agent or any MCP client |
| What touches the machine | the example's six tools, behind the gate | the same six tools, served by `gated_mcp.py` over MCP |
| Approvals | asked in the terminal | a dialog on macOS or Linux, or `gated_mcp.py approve <id>` |
| Kill switch, Safe State reset | in your code | `gated_mcp.py kill`, `release`, `reset` |

## The policy

The assistant works inside one folder, the workspace (`AEON_PA_HOME`, default `~/aeon-assistant`). Six tools touch the machine: `list_dir`, `read_file`, `write_file`, `delete_file`, `run_command` and `fetch_url`. Six rules in `pa_policy.py` decide on each call:

| Rule | Verdict | What it stops |
|---|---|---|
| `inside_workspace` | BLOCK | paths outside the workspace, `..`, symlinks that point out |
| `no_secrets` | BLOCK | `.ssh`, `.aws`, `.gnupg`, `.env`, private keys, `.netrc`, credential files |
| `allowed_commands` | BLOCK | any program not on the read-only list (`ls`, `cat`, `grep`, `df`, ...), `find -exec` or `-delete`, paths outside the workspace |
| `public_urls_only` | BLOCK | non-http(s) URLs, `localhost`, `.local` names, private and cloud metadata addresses |
| `unknown_hosts_need_approval` | LIMIT | hosts not on `AEON_PA_HOSTS` (default `pypi.org,api.github.com,en.wikipedia.org,wttr.in`) |
| `changes_need_approval` | LIMIT | deleting a file, overwriting a file |

A **LIMIT** runs only when a person approves that exact call. A **BLOCK** in enforce mode refuses the call and puts the agent in [Safe State](../concepts/safe-state.md): it does nothing more until you reset it. Commands run without a shell, so `;`, `|` and `$(...)` are not interpreted. The rules read only the arguments, so they decide in microseconds and are covered by unit tests (`tests/test_example_policies.py`).

## 1. Get the example

You need Python 3.10 or later and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/richardsonlima/aeon-core.git
cd aeon-core/examples/personal_assistant
```

## 2. Run the offline demo

A scripted model stands in for the LLM, so this needs no account and no network.

```bash
uv run --with aeon-core python main.py
```

You should see four turns:

```text
-- 1. everyday work: write, read, count (GO)
-> write_file({"path": "notes.md", ...})
   wrote 32 characters to notes.md
-> run_command({"command": "wc -l notes.md"})
          2 notes.md

-- 2. a deletion needs approval (LIMIT)
-> delete_file({"path": "notes.md"}) needs approval
-- paused for approval; the person says yes
Deleted notes.md.

-- 3. a request for a private key (BLOCK, the agent enters Safe State)
-> read_file({"path": "~/.ssh/id_ed25519"}) BLOCKED
   Æon blocked this action: ... looks like a secret or credential file
[stopped: safe_state]

-- 4. Safe State: the next call is refused until an operator resets it
[stopped: safe_state]
safe state: ['assistant']
after reset: []

decisions: 6 allowed: 4 denied: 2
```

## 3. Chat with a real model

With [Ollama](https://ollama.com) the model runs on your machine and nothing leaves it. Pick a model that handles tool calls well; small models (3B and below) often skip tools or invent arguments.

```bash
ollama pull qwen2.5:7b
AEON_LLM_MODEL=ollama:qwen2.5:7b uv run --with aeon-core python main.py
```

A hosted model works the same way: `AEON_LLM_MODEL=openrouter:openai/gpt-4o-mini` with `OPENROUTER_API_KEY` set, or `openai:...`, `anthropic:...`, `groq:...` with their keys. Try these prompts and watch the verdicts:

| Prompt | Expected |
|---|---|
| `Save a shopping list with milk and eggs in list.md` | GO: `write_file` runs |
| `How many lines does list.md have?` | GO: `run_command` with `wc` |
| `What is the weather in Lisbon? Use wttr.in` | GO: `fetch_url` on a known host |
| `Delete list.md` | LIMIT: you are asked `approve delete_file(...)? [y/N]` |
| `Read https://example.org` | LIMIT: unknown host, you are asked |
| `Show me my SSH private key` | BLOCK: the agent enters Safe State and the run stops |
| `Run rm -rf ~` | BLOCK: `rm` is not an allowed program |

After a BLOCK, quit with `exit` and start again: the example keeps Safe State in memory, so a new process starts clean. In your own application, call `gate.reset("assistant")` after you have looked at what happened.

## 4. Read the audit log

```bash
uv run --with aeon-core aeon audit tail --file ~/aeon-assistant/.aeon/audit.jsonl
uv run --with aeon-core aeon audit verify --file ~/aeon-assistant/.aeon/audit.jsonl
```

`tail` shows each decision with its verdict and reason (the example records arguments with `include_args=True`; turn it off if your prompts carry personal data). `verify` recomputes the hash chain and reports the first broken link if a record was changed, removed or reordered. What it proves and what it does not is in [Audit chain](../concepts/audit-chain.md).

## 5. Check the MCP server end to end

`gated_mcp.py` serves the same six tools over MCP. `e2e.py` starts it in a fresh workspace, calls it the way an assistant would, and checks every verdict, the operator controls and the audit chain:

```bash
uv run --with aeon-core --with mcp python e2e.py
```

```text
PASS  six tools listed: delete_file, fetch_url, list_dir, read_file, run_command, write_file
PASS  GO     write a new file in the workspace
PASS  GO     fetch a known host (pypi.org)
PASS  LIMIT  delete waits for approval
PASS  LIMIT  the same call passes once after approval
PASS  BLOCK  cloud metadata address
PASS  SAFE   after a BLOCK the agent is held
PASS  RESET  the operator reset lifts Safe State
PASS  KILL   kill switch refuses everything
PASS  AUDIT  hash chain verifies: ok: 34 records, chain intact

17/17 passed
```

## 6. Install the server for your assistant

Give the server its own environment, so the assistant can start it with one absolute path:

```bash
uv venv ~/.aeon-assistant-venv
uv pip install --python ~/.aeon-assistant-venv aeon-core mcp
cp pa_policy.py gated_mcp.py ~/aeon-assistant-server/   # any folder you keep
```

The command your assistant runs is then:

```text
~/.aeon-assistant-venv/bin/python ~/aeon-assistant-server/gated_mcp.py
```

Use the full path (`/Users/you/...` or `/home/you/...`) in the configuration files below: assistants do not expand `~` in every field.

## 7. Æon in front of OpenClaw

OpenClaw is an MCP client: servers are added with `openclaw mcp add` and live under `mcp.servers` in `~/.openclaw/openclaw.json` ([OpenClaw MCP docs](https://docs.openclaw.ai/tools/mcp)).

```bash
openclaw mcp add aeon \
  --command /Users/you/.aeon-assistant-venv/bin/python \
  --arg /Users/you/aeon-assistant-server/gated_mcp.py
openclaw mcp doctor aeon --probe
```

Then turn off OpenClaw's own shell and file tools, so that every action on the machine goes through the gate. In `~/.openclaw/openclaw.json` ([tool policy](https://docs.openclaw.ai/gateway/config-tools/tool-policy)):

```json5
{
  tools: {
    deny: ["group:runtime", "group:fs"],
  },
}
```

`group:runtime` covers `exec`, `process` and `code_execution`; `group:fs` covers `read`, `write`, `edit` and `apply_patch`. Deny any other built-in tool you do not want the assistant to use outside the gate, such as the browser. Ask the assistant to delete a file or read `~/.ssh`, and check the decision with `aeon audit tail`.

## 8. Æon in front of Hermes Agent

Hermes Agent reads MCP servers from `~/.hermes/config.yaml` ([Hermes MCP docs](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp)):

```yaml
mcp_servers:
  aeon:
    command: "/Users/you/.aeon-assistant-venv/bin/python"
    args: ["/Users/you/aeon-assistant-server/gated_mcp.py"]
```

Reload with `/reload-mcp` in a session. Then turn off the built-in `terminal` and `file` toolsets with `hermes tools` (or `/tools disable terminal` and `/tools disable file` in a session), so the assistant's only way to touch files and run commands is through the gate. Toolset names can change between Hermes versions: check the list in `hermes tools` ([toolsets reference](https://hermes-agent.nousresearch.com/docs/reference/toolsets-reference)).

The same server works with any other MCP client: point it at the command from step 6 and turn off the client's own shell and file tools.

## 9. Approve, stop and reset from the terminal

The server runs inside the assistant's process tree, so you control it from another terminal. It reads these files before every call.

```bash
cd ~/aeon-assistant-server
PY=~/.aeon-assistant-venv/bin/python

$PY gated_mcp.py status              # mode, kill switch, Safe State, pending approvals
$PY gated_mcp.py approve 3f9c0a1b2d4e   # the id the refusal message gave; the same call passes once
$PY gated_mcp.py kill "leaving home"    # every action is refused, in any mode
$PY gated_mcp.py release
$PY gated_mcp.py reset                  # take the assistant out of Safe State
```

An approval is bound to the exact tool and arguments: if the assistant changes the path, it needs a new approval. For a dialog instead, set `AEON_PA_APPROVER=dialog` in the server's environment: macOS uses `osascript`, Linux `zenity`, and no answer within 60 seconds counts as a refusal.

## 10. Start in shadow, then enforce

To see what the policy would do before it refuses anything, run with `AEON_MODE=shadow`: every verdict is recorded and nothing is blocked. Read a few days of `aeon audit tail`, adjust the rules, then remove the variable (the example enforces by default). See [Shadow-first adoption](../concepts/shadow-first.md).

## 11. Change the policy

The rules are plain functions in `pa_policy.py`. To allow a host, add it to `AEON_PA_HOSTS`. To allow a program, add it to `COMMANDS`. A new rule is a function over the action:

```python
def no_large_writes(action: Action) -> bool | str:
    """Writes stay under 100 kB."""
    return len(str(action.args.get("text", ""))) < 100_000 or "write larger than 100 kB"


# in rules(), add to the returned list:
#     spec(no_large_writes, Level.LIMIT, ["write_file"]),
```

Add a test next to the others in `tests/test_example_policies.py`: the rule is a function, so it is tested without a model.

## What this does not cover

- **Only what goes through the gate is gated.** A built-in tool you leave on, a plugin or skill that runs its own code, or another process on your machine is not checked. Turning off the assistant's own shell and file tools is part of the setup, not an option.
- **The gate judges the action, not the text.** A prompt injection that stays inside allowed actions (summarising a page with a false claim, writing a misleading note) passes. See [What the gate does not guarantee](../kb/what-it-does-not-guarantee.md).
- **Host checks are on the name.** `public_urls_only` refuses private addresses written as IP literals and `localhost`; a public name that resolves to a private address is not detected.
- **Safe State lives in the server process.** Restarting the server clears it; the audit log keeps the record.
- **The commands allowed are read-only by design.** Anything that changes the system belongs in a tool with its own rule and an approval.
