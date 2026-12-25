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
| `--listen [HOST:]PORT`, `--listen-token VARIABLE` | Serve clients over HTTP on the loopback interface instead of stdio: see [Clients over HTTP](#clients-over-http). |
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

## Clients over HTTP

By default the client starts the proxy and talks to it over stdio. With `--listen` the proxy runs on its own and clients reach it by URL, so several of them can share one gate, one server and one audit log:

```bash
export AEON_PROXY_TOKEN="$(openssl rand -hex 32)"
aeon mcp proxy --server files --listen 8790 --listen-token AEON_PROXY_TOKEN \
  -- npx -y @modelcontextprotocol/server-filesystem /home/me/notes
```

The client's configuration then names `http://127.0.0.1:8790/mcp` and sends the header `Authorization: Bearer <token>`.

- It listens on `127.0.0.1` (default; `localhost` means the same) or `::1` only, because there is no TLS. Any other address is an error. Give clients the address the proxy prints, not `localhost`: a client may try `::1` first and send the token to whatever listens there.
- The token is required. `--listen-token` takes the name of an environment variable, never the token, which must have at least 16 visible ASCII characters. It is not logged, not written to the audit log and not passed to the server.
- A request is refused before the gate sees it when the token is missing or wrong (401), or when its `Host` or `Origin` is not the proxy's own address (403), which is what a web page in a browser would send.
- Each `POST` carries one JSON-RPC message of at most 4 MiB and gets one JSON answer. There is no session and no event stream: `GET` and `DELETE` answer 405, and the client is not told when the tool list changes, so it sees the change the next time it lists the tools. At most 32 requests are served at the same time, and a request not received within 15 seconds is dropped.
- The front speaks MCP protocol versions up to `2025-06-18`. A newer client falls back to `initialize` if it supports those versions.
- Every client has the same token and counts as the same agent. A `BLOCK` caused by one client puts that agent in Safe State for all of them.
- Calls are decided at the same time, in threads. The gate and the built-in rules allow for that; an axiom of your own that keeps state (a counter, for example) needs a lock.
- The proxy runs until it gets `Ctrl+C` or `SIGTERM`. It then waits up to 10 seconds for the calls in flight, stops the server and closes the audit log.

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

## Find servers that skip the proxy

`aeon doctor` reads the MCP client configurations of the project (`.mcp.json`, `.cursor/mcp.json` and `.vscode/mcp.json`) and warns about each server that is not started through `aeon mcp proxy`. Add any other file with `--mcp-config FILE`; files outside the project are never looked for. It shows server names only, never commands, arguments, URLs or variables. A proxy the configuration starts in shadow mode is pointed out, but the mode set in `aeon.toml` (shadow by default) is not read here. A server on a loopback URL is listed as not checked, because the URL does not say whether a proxy answers there. The check reads configuration, not running processes: a clean result does not mean that every server is behind the gate.

## What this does not do

See known limits 50 to 53: the client, or anything else on the machine, can still start the server directly; there is one server per proxy, and its HTTP front is for the local machine only; provenance is not tracked in the proxy; and a `BLOCK` stops the whole proxy. The limits of [`GatedMcp`](mcp-client.md) (40 to 45) apply too.
