"""Gate latency at each trust boundary the code has today, with bootstrap confidence intervals.

Every row times one call of a no-op tool that crosses one boundary and reaches the gate.
The same gate is used everywhere: one axiom that always passes, enforce mode, no baseline
monitor, audit off, so the rows differ only in the path in front of the gate.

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
from collections.abc import Callable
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


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=20_000)
    ap.add_argument("--warmup", type=int, default=2_000)
    ap.add_argument("--rounds", type=int, default=200, help="bootstrap resamples")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    rng = random.Random(a.seed)
    rows = []
    for name, fn in boundaries().items():
        if fn is None:
            rows.append({"boundary": name, "skipped": "needs the runtime extra"})
            print(f"{name:<9} skipped (needs the runtime extra)")
            continue
        n = a.samples if name != "subagent" else max(1, a.samples // 10)
        w = a.warmup if name != "subagent" else max(1, a.warmup // 10)
        us = time_calls(fn, n, w)
        row = {
            "boundary": name,
            "latency_us": summarize(us),
            "ci95_us": {
                "p50": bootstrap(us, 0.5, a.rounds, rng),
                "p99": bootstrap(us, 0.99, a.rounds, rng),
            },
        }
        rows.append(row)
        s, ci = row["latency_us"], row["ci95_us"]
        print(
            f"{name:<9} n={s['n']:>6} p50={s['p50']:8.1f}us "
            f"[{ci['p50'][0]:.1f}, {ci['p50'][1]:.1f}] "
            f"p99={s['p99']:8.1f}us [{ci['p99'][0]:.1f}, {ci['p99'][1]:.1f}] max={s['max']:.0f}us"
        )
    path = write(
        "boundary_latency",
        {
            "description": (
                "Latency of one no-op tool call at each trust boundary, through the same gate "
                "(1 passing axiom, enforce, no monitor, audit off)."
            ),
            "parameters": {
                "samples": a.samples,
                "samples_subagent": max(1, a.samples // 10),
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
