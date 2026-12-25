"""Gate latency at each trust boundary the code has today, with bootstrap confidence intervals.

Every row times one call of a no-op tool that crosses one boundary and reaches the gate.
The same gate is used everywhere: one axiom that always passes, enforce mode, no baseline
monitor, audit off, so the rows differ only in the path in front of the gate. The two proxy
rows also run the pin rule, as the real command does, so they have two axioms.

- ``direct``: the no-op tool called as a Python function, no gate. The floor.
- ``gate``: ``Gate.decide`` alone, as in ``bench_gate.py``.
- ``local``: ``ToolBox.call``, the path every adapter and the agent loop use for local tools.
- ``mcp``: one ``tools/call`` of ``aeon_check_action`` on the gate's MCP server, from a JSON line
  to a JSON line, in process (the stdio transport itself is not timed).
- ``http``: ``POST /v1/actions/evaluate`` through the ASGI test client, in process, with
  auth and validation (no socket; needs the ``runtime`` extra, skipped without it).
- ``subagent``: one ``Team`` run whose coordinator delegates once to a member, with model
  replies served from a script, so it times two agent loops and one gate decision (the
  ``delegate_to_w`` call; the member has no tools) with no model latency at all.
- ``upstream``: one call of a no-op MCP server session on its event loop thread, no gate. The
  floor of the two proxy rows.
- ``proxy``: the same call as a ``tools/call`` through ``aeon mcp proxy``, from a JSON line to
  a JSON line, in process: the gate decides, then the no-op session is called.
- ``proxy-http``: the same through the proxy's HTTP front, over a real loopback socket with a
  new connection per call, as the front serves them.

Confidence intervals: percentile bootstrap (seeded) over the samples of each row, for p50
and p99. They describe sampling noise on this machine in this run, not variation between
machines or runs. The bootstrap treats consecutive timings as independent, which they are
not quite (GC pauses and frequency scaling come in runs), so the intervals are too narrow,
most of all for p99.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from _common import pct, summarize, write

from aeon.adapters.plain import ToolBox
from aeon.axioms import Action, AxiomSpec, Gate, Level

AXIOM = AxiomSpec("pass", lambda a: True, Level.BLOCK)


def make_gate() -> Gate:
    return Gate([AXIOM], mode="enforce")


def noop() -> str:
    """Do nothing."""
    return "ok"


class Replay:
    """A Chat Completions client that cycles through fixed replies."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        self.replies = replies
        self.i = 0
        self.chat = self
        self.completions = self

    def create(self, **_: Any) -> dict[str, Any]:
        reply = self.replies[self.i % len(self.replies)]
        self.i += 1
        return reply


def _say(text: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def _delegate(member: str) -> dict[str, Any]:
    fn = {"name": f"delegate_to_{member}", "arguments": json.dumps({"task": "t"})}
    msg = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": fn}],
    }
    return {"choices": [{"message": msg}], "usage": {"total_tokens": 5}}


def bootstrap(xs: list[float], p: float, rounds: int, rng: random.Random) -> list[float]:
    """Return the 95% percentile-bootstrap interval of the p-th percentile of ``xs``."""
    n = len(xs)
    stats = []
    for _ in range(rounds):
        sample = sorted(xs[rng.randrange(n)] for _ in range(n))
        stats.append(pct(sample, p))
    stats.sort()
    return [pct(stats, 0.025), pct(stats, 0.975)]


def time_calls(fn: Callable[[], Any], samples: int, warmup: int) -> list[float]:
    for _ in range(warmup):
        fn()
    clock = time.perf_counter_ns
    out = []
    for _ in range(samples):
        t0 = clock()
        fn()
        out.append((clock() - t0) / 1e3)
    return out


def boundaries() -> dict[str, Callable[[], Any] | None]:
    gate = make_gate()
    act = Action("noop", {})
    box = ToolBox(gate=gate, agent="bench")
    box.add("noop", noop)

    from aeon.config import Config
    from aeon.runtime.mcp import McpServer

    mcp = McpServer(gate, config=Config())
    line = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "aeon_check_action", "arguments": {"tool": "noop", "args": {}}},
        }
    )

    def mcp_call() -> None:
        reply = mcp.handle_line(line)
        assert reply is not None
        assert "result" in reply, reply
        assert not reply["result"].get("isError"), reply
        json.dumps(reply)

    rows: dict[str, Callable[[], Any] | None] = {
        "direct": noop,
        "gate": lambda: gate.decide(act),
        "local": lambda: box.call("noop", {}),
        "mcp": mcp_call,
        "http": None,
        "subagent": None,
    }

    try:
        from fastapi.testclient import TestClient

        from aeon.runtime.app import create_app
    except (ImportError, RuntimeError):  # starlette raises RuntimeError without httpx
        pass
    else:
        token = "bench-token"  # in-process test client only
        # its own gate: create_app subscribes a listener to the gate it is given, which
        # would slow every other row down
        client = TestClient(create_app(make_gate(), config=Config(), token=token))
        headers = {"authorization": f"Bearer {token}"}
        body = {"tool": "noop", "args": {}, "agent": "bench"}

        def http_call() -> None:
            r = client.post("/v1/actions/evaluate", json=body, headers=headers)
            assert r.status_code == 200, r.text

        rows["http"] = http_call

    from aeon.agents import Agent, Team

    member = Agent("m", name="w", client=Replay(_say("ok")), gate=gate)
    team = Team([member], "m", gate=gate, client=Replay(_delegate("w"), _say("done")))

    def subagent_call() -> None:
        out = team.run("go")
        assert out.content == "done", out.content

    rows["subagent"] = subagent_call
    return rows


class NoopSession:
    """An MCP client session whose only tool does nothing."""

    async def list_tools(self, cursor: str | None = None) -> dict[str, Any]:
        schema = {"type": "object", "properties": {}}
        return {"tools": [{"name": "noop", "description": "Do nothing.", "inputSchema": schema}]}

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": "ok"}]}


@contextmanager
def proxy_boundaries() -> Iterator[dict[str, Callable[[], Any]]]:
    """The rows of the MCP proxy, over a no-op upstream session. Closes everything on exit."""
    import http.client
    import threading

    from aeon.mcp import GatedMcp, PinStore
    from aeon.mcp._http import HttpFront
    from aeon.mcp.proxy import Listen, McpProxy, UpstreamConnection

    session = NoopSession()

    @asynccontextmanager
    async def client() -> Any:
        yield session

    conn = UpstreamConnection(client=client)
    mcp = GatedMcp(conn.open(), server="bench", gate=make_gate(), pins=PinStore(), prefix=False)
    for spec in mcp.axioms():  # the pin rule, as the command adds it
        mcp.gate.axioms.add(spec)
    conn.run(mcp.refresh())
    proxy = McpProxy(mcp, conn)
    token = "bench-token-bench-token"
    front = HttpFront(Listen(0, token))
    thread = threading.Thread(target=front.run, args=(proxy.handle,), daemon=True)
    thread.start()
    port = front.server_address[1]
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "noop", "arguments": {}},
    }
    line = json.dumps(message)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def check(reply: Any) -> None:
        assert reply["result"]["content"][0]["text"] == "ok", reply

    def proxy_call() -> None:
        reply = proxy.handle_line(line)
        json.dumps(reply)
        check(reply)

    def http_call() -> None:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("POST", "/mcp", line, headers)
        check(json.loads(c.getresponse().read()))
        c.close()

    try:
        yield {
            "upstream": lambda: conn.run(session.call_tool("noop", {})),
            "proxy": proxy_call,
            "proxy-http": http_call,
        }
    finally:
        front.shutdown()
        thread.join(10)
        mcp.close()
        conn.close()


# A row whose call takes a good part of a millisecond gets fewer samples.
FEWER = {"http": 4, "subagent": 10, "upstream": 2, "proxy": 2, "proxy-http": 5}


def interval_job(job: tuple[str, list[float], int, int]) -> dict[str, list[float]]:
    """Both intervals of one row, with a seed of its own so the row order does not matter."""
    name, us, rounds, seed = job
    rng = random.Random(f"{seed}:{name}")
    return {"p50": bootstrap(us, 0.5, rounds, rng), "p99": bootstrap(us, 0.99, rounds, rng)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=20_000)
    ap.add_argument("--warmup", type=int, default=2_000)
    ap.add_argument("--rounds", type=int, default=200, help="bootstrap resamples")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    timed: dict[str, list[float] | None] = {}

    def time_rows(calls: dict[str, Callable[[], Any] | None]) -> None:
        for name, fn in calls.items():
            by = FEWER.get(name, 1)
            samples, warmup = max(1, a.samples // by), max(1, a.warmup // by)
            timed[name] = None if fn is None else time_calls(fn, samples, warmup)

    time_rows(boundaries())
    with proxy_boundaries() as calls:
        time_rows(dict(calls))
    # timing is over: the intervals can use every core
    jobs = [(name, us, a.rounds, a.seed) for name, us in timed.items() if us is not None]
    with ProcessPoolExecutor() as pool:
        intervals = dict(zip((j[0] for j in jobs), pool.map(interval_job, jobs), strict=True))
    rows = []
    for name, us in timed.items():
        if us is None:
            rows.append({"boundary": name, "skipped": "needs the runtime extra"})
            print(f"{name:<10} skipped (needs the runtime extra)")
            continue
        s, ci = summarize(us), intervals[name]
        rows.append({"boundary": name, "latency_us": s, "ci95_us": ci})
        print(
            f"{name:<10} n={s['n']:>6} p50={s['p50']:8.1f}us "
            f"[{ci['p50'][0]:.1f}, {ci['p50'][1]:.1f}] "
            f"p99={s['p99']:8.1f}us [{ci['p99'][0]:.1f}, {ci['p99'][1]:.1f}] max={s['max']:.0f}us"
        )
    path = write(
        "boundary_latency",
        {
            "description": (
                "Latency of one no-op tool call at each trust boundary, through the same gate "
                "(1 passing axiom, enforce, no monitor, audit off; the proxy rows add the pin "
                "rule)."
            ),
            "parameters": {
                "samples": a.samples,
                "samples_divided_by": FEWER,
                "warmup_excluded": a.warmup,
                "bootstrap_rounds": a.rounds,
                "seed": a.seed,
                "ci": "95% percentile bootstrap over the samples of the row",
            },
            "rows": rows,
        },
    )
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
