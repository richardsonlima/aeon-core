# Put the gate in front of an MCP server (proxy)

!!! warning "Unreleased"
    Unreleased: in `main`, not on PyPI yet.

`aeon mcp proxy` sits between an MCP client (an IDE, a desktop assistant, an agent) and one MCP server. The client starts the proxy instead of the server; the proxy starts the server, lists its tools through [`GatedMcp`](mcp-client.md) and serves them under their own names. Every `tools/call` is decided by the gate before it reaches the server. Nothing changes in the agent or the server.

```bash
pip install 'aeon-core[mcp]'
```

The extra installs the `mcp` package (version 2.3 or later, below 3), which the proxy uses to talk to the server. The gate and the front of the proxy are standard library only.

## Use

In the client's configuration, replace the server's command with the proxy and put the server's command after `--`:

```json
{
  "mcpServers": {
    "files": {
      "command": "aeon",
      "args": ["mcp", "proxy", "--server", "files", "--lock", "/home/me/aeon-mcp.lock.json",
               "--", "npx", "-y", "@modelcontextprotocol/server-filesystem", "/home/me/notes"]
    }
  }
}
```

The gate comes from `aeon.toml` (discovered from the working directory, or `aeon --config PATH mcp proxy ...`), with its mode, axioms and audit log. `--mode shadow|enforce` overrides the mode. Shadow first, as everywhere else: in shadow the proxy records what it would have refused and lets every call through.

| Option | Meaning |
|---|---|
| `--server NAME` | A label for the server, used in pins, events and actions (`[A-Za-z0-9_.-]`, no `__`). |
| `--lock FILE` | The lock file (default `aeon-mcp.lock.json`). |
| `--policy record\|lock` | `record` (default) pins tools at first sight and writes the lock file after every listing; a later change is only an `ALERT`. `lock` serves only pinned, unchanged tools in enforce mode: use it to keep a changed tool away from the client. |
| `--allow TOOL`, `--deny TOOL` | Expose only these tools, or never these (repeatable). |
| `--env NAME` | Pass this environment variable to the server (repeatable). |
| `--timeout SECONDS` | Limit for starting the server and for each tool call (default 30). A call past it is cancelled and reported as failed. |

## What the client sees

- `tools/list`: the server's tools with the server's own names, descriptions and schemas. Under `--policy lock` in enforce mode, a tool without a pin, or whose description or schema changed, is not listed.
- `tools/call`: the gate decides first. A `BLOCK` or a `LIMIT` comes back as a result with `isError: true` and the gate's reason, and the server is not called. The proxy has no one to ask for an approval, so in enforce mode a `LIMIT` refuses the call. Otherwise the server's result is passed through as it is (text, structured content and other content types), cut to text above 4 MiB.
- When the server says its tool list changed, the proxy lists it again (at most once a second), compares the pins and tells the client with `notifications/tools/list_changed`.

`--check-args limit` (or `alert`, `block`) also checks each call's arguments against the tool's input schema before it reaches the server: see [Check the arguments](mcp-client.md#check-the-arguments). It is off by default. With `limit`, a malformed call is refused and the proxy keeps serving. `--check-output` records results whose structured content does not fit the tool's output schema; the result is still passed to the client.

The proxy has one agent name for every call. A `BLOCK` puts that agent in Safe State, so after it every call through the proxy is refused until the proxy is started again. Prefer `LIMIT` for rules that should stop one call and not the whole server. If the server process exits, every later call says so (`the upstream MCP server is gone`) until the proxy is started again.

## Starting the server

- The server is started from the program and arguments after `--`, without a shell: no `~`, `$VAR`, globs, pipes or `;` are expanded.
- It gets only a few safe environment variables (`PATH`, `HOME`, `LANG`, the temporary directory and, on Windows, the system ones) plus those named with `--env`. Keep the server's credentials in the proxy's environment and name them, so the client's configuration does not hold them.
- The server's command comes only from the command line, which the client's configuration holds. It is never read from `aeon.toml`.

## A server over HTTP

For a server reached over the MCP streamable HTTP transport, give `--url` instead of a command:

```bash
export FILES_MCP_AUTH="Bearer ..."   # in the proxy's environment, not in the client's config
aeon mcp proxy --server files --url https://mcp.example.com/mcp \
  --header Authorization=FILES_MCP_AUTH
```

- The URL must be `https`, or `http` to exactly `localhost`, `127.0.0.1` or `::1`, and must not carry a user name or password. `localhost` is taken by name, so keep it pointing at the loopback interface.
- `--header NAME=VARIABLE` sends header `NAME` with the value of environment variable `VARIABLE`. The value never appears on the command line, in logs or in the audit log.
- An error reaching the server is reported by its type only, because its text may hold the URL.

## Who the server says it is

When the proxy starts it writes an `mcp.upstream` event to the audit log: the transport, the program name and the number of its arguments (stdio) or the URL's `scheme://host:port` (HTTP), and the name, version and protocol version the server declared. The server's declaration is recorded as it was sent and is not verified. Arguments, paths, queries and headers are never written.

## Review and approve tools

```bash
aeon mcp list    --server files -- npx -y @modelcontextprotocol/server-filesystem /home/me/notes
aeon mcp diff    --server files -- npx -y ...   # exit 1 when a tool differs from its pin
aeon mcp approve --server files -- npx -y ...   # shows each change and asks
aeon mcp status                                  # the pins in the lock file, no server started
```

`list` and `diff` start the server, list it and compare with the lock file without pinning anything. `diff` prints every field a pin covers (title, description, annotations, input and output schema): in full for a new tool, and the pinned and current value of each changed field. Invisible, control and text direction characters are shown as `<U+XXXX>`, so text hidden from a reader shows up. `approve` does the same, adds the tools that `record` pinned at first sight and nobody reviewed yet (shown in full), asks once and pins or marks reviewed what you accept; it runs only in a terminal, never from a pipe or a script. `--tool NAME` limits it to some tools. `approve --json` lists the tools it pinned under `pinned` and the ones it only marked reviewed under `reviewed`. `status` marks the pins nobody reviewed. A lock file written before this flag existed loads with every pin not reviewed, including pins a person approved: run `approve` once to mark them again.

## What this does not do

See known limits 50 to 53: the client, or anything else on the machine, can still start the server directly; there is one server per proxy, and clients reach the proxy over stdio only; provenance is not tracked in the proxy; and a `BLOCK` stops the whole proxy. The limits of [`GatedMcp`](mcp-client.md) (40 to 45) apply too.
