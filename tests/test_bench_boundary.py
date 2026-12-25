"""Smoke tests for benchmarks/bench_boundary.py, so the benchmark does not rot."""

from __future__ import annotations

import importlib.util
import random
import sys
from pathlib import Path
from types import ModuleType

import pytest

BENCH = Path(__file__).resolve().parents[1] / "benchmarks"


def _load() -> ModuleType:
    sys.path.insert(0, str(BENCH))  # the benchmark imports its sibling _common
    try:
        spec = importlib.util.spec_from_file_location("bench_boundary", BENCH / "bench_boundary.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(BENCH))
        sys.modules.pop("_common", None)


bb = _load()


def test_every_boundary_runs_and_reaches_the_gate() -> None:
    rows = bb.boundaries()
    assert set(rows) == {"direct", "gate", "local", "mcp", "http", "subagent"}
    for name, fn in rows.items():
        if fn is None:
            assert name == "http"  # only without the runtime extra
            continue
        fn()


def test_boundaries_go_through_one_gate_that_records_each_call() -> None:
    gate = bb.make_gate()
    seen: list[str] = []
    gate.decide = (lambda orig: lambda a: seen.append(a.tool) or orig(a))(gate.decide)  # type: ignore[method-assign]
    original = bb.make_gate
    bb.make_gate = lambda: gate
    try:
        rows = bb.boundaries()
        for name in ("gate", "local", "mcp", "subagent"):
            seen.clear()
            fn = rows[name]
            assert fn is not None
            fn()
            assert seen, f"{name} did not reach the gate"
    finally:
        bb.make_gate = original


def test_subagent_row_delegates_exactly_once() -> None:
    gate = bb.make_gate()
    seen: list[str] = []
    gate.decide = (lambda orig: lambda a: seen.append(a.tool) or orig(a))(gate.decide)  # type: ignore[method-assign]
    original = bb.make_gate
    bb.make_gate = lambda: gate
    try:
        fn = bb.boundaries()["subagent"]
        assert fn is not None
        seen.clear()
        fn()
        assert seen == ["delegate_to_w"]
    finally:
        bb.make_gate = original


def test_http_row_has_its_own_gate() -> None:
    gate = bb.make_gate()
    original = bb.make_gate
    calls: list[int] = []

    def counting() -> object:
        calls.append(1)
        return gate if len(calls) == 1 else original()

    bb.make_gate = counting
    try:
        rows = bb.boundaries()
    finally:
        bb.make_gate = original
    if rows["http"] is None:
        pytest.skip("needs the runtime extra")
    assert len(calls) == 2
    assert not gate._subscribers  # the rows that are timed against `gate` carry no listener


def test_bootstrap_interval_brackets_the_percentile() -> None:
    rng = random.Random(1)
    xs = [float(i) for i in range(1, 1001)]
    lo, hi = bb.bootstrap(xs, 0.5, 100, rng)
    assert lo <= 500.0 <= hi
    assert hi - lo < 100


def test_bootstrap_of_constant_data_is_a_point() -> None:
    assert bb.bootstrap([3.0] * 50, 0.99, 20, random.Random(0)) == [3.0, 3.0]


def test_time_calls_returns_one_sample_per_call() -> None:
    calls: list[int] = []
    out = bb.time_calls(lambda: calls.append(1), samples=7, warmup=3)
    assert len(out) == 7
    assert len(calls) == 10
    assert all(x >= 0 for x in out)


@pytest.mark.parametrize("reply", [0, 1, 2, 3])
def test_replay_cycles_replies(reply: int) -> None:
    client = bb.Replay({"a": 1}, {"b": 2})
    got = [client.chat.completions.create() for _ in range(reply + 1)]
    assert got[-1] == ({"a": 1} if reply % 2 == 0 else {"b": 2})


def test_the_proxy_rows_call_the_server_through_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = bb.make_gate()
    seen: list[str] = []
    gate.decide = (lambda orig: lambda a: seen.append(a.boundary) or orig(a))(gate.decide)  # type: ignore[method-assign]
    monkeypatch.setattr(bb, "make_gate", lambda: gate)
    with bb.proxy_boundaries() as rows:
        assert list(rows) == ["upstream", "proxy", "proxy-http"]
        rows["upstream"]()
        assert seen == []  # the floor has no gate
        rows["proxy"]()
        rows["proxy-http"]()
        assert seen == ["mcp", "mcp"]


def test_intervals_do_not_depend_on_the_order_of_the_rows() -> None:
    xs = [float(i) for i in range(200)]
    first = bb.interval_job(("a", xs, 20, 7))
    bb.interval_job(("b", xs, 20, 7))
    assert bb.interval_job(("a", xs, 20, 7)) == first
