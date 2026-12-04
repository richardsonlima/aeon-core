# Personal assistant example

A personal assistant for your own computer, with every tool call behind the gate. Six tools touch the machine (list, read, write and delete files, run a command, fetch a URL); the rules in `pa_policy.py` decide on each call before it runs, and every decision goes into a hash-chained audit log. The assistant works inside one folder, `AEON_PA_HOME` (default `~/aeon-assistant`).

| File | What it is |
|---|---|
| `pa_policy.py` | the tools and the six rules (BLOCK: outside the workspace, secrets, unlisted programs, private addresses; LIMIT: unknown hosts, delete or overwrite) |
| `main.py` | the assistant on its own: offline demo, or a terminal chat with a real model |
| `gated_mcp.py` | the same tools as an MCP server, for OpenClaw, Hermes Agent or any MCP client, with approvals, kill switch and Safe State reset from the terminal |
| `e2e.py` | an MCP client that checks every verdict against the server (17 checks) |

```bash
python main.py                                       # offline demo: GO, LIMIT, BLOCK, Safe State
AEON_LLM_MODEL=ollama:qwen2.5:7b python main.py      # chat with a local model
uv run --with aeon-core --with mcp python e2e.py     # end-to-end check of the MCP server
```

The full walkthrough, including OpenClaw and Hermes Agent, is in the [personal assistant guide](https://www.richardsonlima.com.br/aeon/docs/guides/personal-assistant/).
