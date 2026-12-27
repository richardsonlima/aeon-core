from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from aeon.adapters import GuardedTool, ToolBox, guard_tools
from aeon.adapters import anthropic as anth
from aeon.adapters import openai as oai
from aeon.axioms import Action, ActionBlocked, ActionLimited, Gate, Level, axiom
from aeon.axioms.builtin import deny_tools
from aeon.baseline import Monitor
from tests.conftest import ListSink


@pytest.fixture
def box(gate: Gate) -> ToolBox:
    gate.axioms.add(deny_tools(["delete_file"]))
    b = ToolBox(gate=gate, agent="t")

    @b.tool
    def read_file(path: str, limit: int = 10) -> str:
        """Read a file."""
        return f"contents of {path}"

    @b.tool
    def delete_file(path: str) -> str:
        return f"deleted {path}"

    @b.tool
    def boom() -> str:
        raise RuntimeError("kaput")

    return b


# -- plain ------------------------------------------------------------------------------


def test_toolbox_call_runs_and_audits(box: ToolBox, sink: ListSink) -> None:
    assert box.call("read_file", {"path": "a"}) == "contents of a"
    assert sink.of("decision")[0]["tool"] == "read_file"
    assert sink.of("decision")[0]["agent"] == "t"
    assert sink.of("result")[0]["ok"] is True


def test_toolbox_blocked_propagates(box: ToolBox) -> None:
    with pytest.raises(ActionBlocked):
        box.call("delete_file", {"path": "x"})


def test_toolbox_unknown_tool(box: ToolBox) -> None:
    with pytest.raises(KeyError, match="unknown tool 'nope'"):
        box.call("nope", {})


def test_toolbox_add_and_executor(gate: Gate) -> None:
    b = ToolBox(gate=gate)
    b.add("echo", lambda text: text)
    run = b.as_executor()
    assert run("echo", {"text": "hi"}) == "hi"
    assert "echo" in b


def test_toolbox_safe_call(box: ToolBox) -> None:
    assert box.safe_call("read_file", {"path": "a"}) == "contents of a"
    assert "unknown tool" in box.safe_call("nope")
    assert "RuntimeError: kaput" in box.safe_call("boom")
    assert box.safe_call("delete_file", {"path": "a"}).startswith("Æon blocked this action:")


def test_toolbox_acall_sync_and_async(gate: Gate) -> None:
    b = ToolBox(gate=gate)

    async def aecho(text: str) -> str:
        return text.upper()

    b.add("aecho", aecho)
    b.add("echo", lambda text: text)
    assert asyncio.run(b.acall("aecho", {"text": "hi"})) == "HI"
    assert asyncio.run(b.acall("echo", {"text": "hi"})) == "hi"


def test_toolbox_default_gate_is_lazy() -> None:
    b = ToolBox()
    b.add("echo", lambda text: text)
    assert b.call("echo", {"text": "x"}) == "x"  # default gate: shadow, audit off


# -- openai -----------------------------------------------------------------------------


def _chat_call(call_id: str, name: str, arguments: str) -> Any:
    return SimpleNamespace(
        id=call_id, type="function", function=SimpleNamespace(name=name, arguments=arguments)
    )


def test_openai_chat_completions_shapes(box: ToolBox, sink: ListSink) -> None:
    msg = SimpleNamespace(
        tool_calls=[
            _chat_call("c1", "read_file", json.dumps({"path": "a"})),
            _chat_call("c2", "delete_file", json.dumps({"path": "prod"})),
        ]
    )
    out = oai.run_tool_calls(msg, box)
    assert out[0] == {"role": "tool", "tool_call_id": "c1", "content": "contents of a"}
    assert out[1]["tool_call_id"] == "c2"
    assert out[1]["content"] == ("Æon blocked this action: tool 'delete_file' is on the deny list")
    verdicts = [d["verdict"] for d in sink.of("decision")]
    assert verdicts == ["GO", "BLOCK"]


def test_openai_accepts_full_completion_and_dicts(box: ToolBox) -> None:
    completion = {
        "choices": [
            {
                "message": {
                    "tool_calls": [
                        {"id": "c1", "function": {"name": "read_file", "arguments": '{"path":"a"}'}}
                    ]
                }
            }
        ]
    }
    out = oai.run_tool_calls(completion, box)
    assert out == [{"role": "tool", "tool_call_id": "c1", "content": "contents of a"}]


def test_openai_no_tool_calls(box: ToolBox) -> None:
    assert oai.run_tool_calls(SimpleNamespace(tool_calls=None), box) == []


def test_openai_responses_shapes(box: ToolBox) -> None:
    resp = SimpleNamespace(
        output=[
            SimpleNamespace(type="message", content=[]),
            SimpleNamespace(
                type="function_call", call_id="r1", name="read_file", arguments='{"path":"a"}'
            ),
            SimpleNamespace(
                type="function_call", call_id="r2", name="delete_file", arguments='{"path":"p"}'
            ),
        ]
    )
    out = oai.run_tool_calls(resp, box)
    assert out[0] == {"type": "function_call_output", "call_id": "r1", "output": "contents of a"}
    assert out[1]["call_id"] == "r2"
    assert out[1]["output"].startswith("Æon blocked this action:")


@pytest.mark.parametrize("raw", ["{not json", "[1, 2]"])
def test_openai_malformed_arguments_become_error_message(
    box: ToolBox, sink: ListSink, raw: str
) -> None:
    out = oai.run_tool_calls(SimpleNamespace(tool_calls=[_chat_call("c1", "read_file", raw)]), box)
    assert out[0]["tool_call_id"] == "c1"
    assert out[0]["content"].startswith("Error: ")
    assert sink.of("decision") == []  # never reached the gate


def test_openai_empty_arguments_and_unknown_tool(box: ToolBox) -> None:
    out = oai.run_tool_calls(
        SimpleNamespace(tool_calls=[_chat_call("c1", "boom", ""), _chat_call("c2", "nope", "{}")]),
        box,
    )
    assert "kaput" in out[0]["content"]
    assert "unknown tool" in out[1]["content"]


def test_openai_tool_specs(box: ToolBox) -> None:
    chat = oai.tool_specs(box)
    spec = next(s for s in chat if s["function"]["name"] == "read_file")["function"]
    assert spec["description"] == "Read a file."
    assert spec["parameters"] == {
        "type": "object",
        "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["path"],
    }
    resp = oai.tool_specs(box, api="responses")
    assert next(s for s in resp if s["name"] == "read_file")["parameters"] == spec["parameters"]


def test_openai_record_usage() -> None:
    gate = Gate(mode="enforce", monitor=Monitor())
    oai.record_usage(SimpleNamespace(usage=SimpleNamespace(total_tokens=150)), gate, "a")
    oai.record_usage(SimpleNamespace(usage=None), gate, "a")
    oai.record_usage({"usage": {"input_tokens": 10, "output_tokens": 5}}, gate, "a")
    assert gate.monitor is not None
    assert gate.monitor._state("a").tokens_total == 165


def test_record_usage_without_monitor(gate: Gate) -> None:
    oai.record_usage(
        SimpleNamespace(usage=SimpleNamespace(total_tokens=5)), gate, "a"
    )  # no monitor: no-op


# -- anthropic --------------------------------------------------------------------------


def test_anthropic_tool_results(box: ToolBox, sink: ListSink) -> None:
    msg = SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text="working"),
            SimpleNamespace(type="tool_use", id="tu1", name="read_file", input={"path": "a"}),
            {"type": "tool_use", "id": "tu3", "name": "boom", "input": {}},
            SimpleNamespace(type="tool_use", id="tu2", name="delete_file", input={"path": "p"}),
        ]
    )
    out = anth.run_tool_uses(msg, box)
    assert out[0] == {
        "type": "tool_result",
        "tool_use_id": "tu1",
        "content": "contents of a",
        "is_error": False,
    }
    assert out[1]["is_error"] is True and "kaput" in out[1]["content"]
    assert out[2]["is_error"] is True
    assert out[2]["tool_use_id"] == "tu2"
    assert out[2]["content"].startswith("Æon blocked this action:")
    assert [d["verdict"] for d in sink.of("decision")] == ["GO", "GO", "BLOCK"]


def test_anthropic_bad_input_is_error(box: ToolBox) -> None:
    msg = SimpleNamespace(
        content=[SimpleNamespace(type="tool_use", id="t", name="read_file", input="{oops")]
    )
    out = anth.run_tool_uses(msg, box)
    assert out[0]["is_error"] is True and out[0]["content"].startswith("Error: ")


def test_anthropic_specs_and_usage(box: ToolBox) -> None:
    spec = next(s for s in anth.tool_specs(box) if s["name"] == "read_file")
    assert spec["input_schema"]["required"] == ["path"]
    assert spec["description"] == "Read a file."
    gate = Gate(mode="enforce", monitor=Monitor())
    anth.record_usage(
        SimpleNamespace(usage=SimpleNamespace(input_tokens=100, output_tokens=25)), gate, "a"
    )
    assert gate.monitor is not None
    assert gate.monitor._state("a").tokens_total == 125


# -- langgraph --------------------------------------------------------------------------


class FakeTool:
    def __init__(self, name: str) -> None:
        self.name = name
        self.description = f"{name} tool"
        self.calls: list[Any] = []

    def invoke(self, input: Any, config: Any = None, **kw: Any) -> str:
        self.calls.append(input)
        return f"{self.name}:{input}"

    async def ainvoke(self, input: Any, config: Any = None, **kw: Any) -> str:
        self.calls.append(input)
        return f"a-{self.name}:{input}"


def test_guard_tools_proxy_allows_and_blocks(gate: Gate, sink: ListSink) -> None:
    gate.axioms.add(deny_tools(["delete_file"]))
    read, delete = FakeTool("read_file"), FakeTool("delete_file")
    g_read, g_delete = guard_tools([read, delete], gate=gate, agent="lg")
    assert isinstance(g_read, GuardedTool)
    assert g_read.name == "read_file" and g_read.description == "read_file tool"
    assert g_read.invoke({"path": "a"}) == "read_file:{'path': 'a'}"
    with pytest.raises(ActionBlocked):
        g_delete.invoke({"path": "p"})
    assert delete.calls == []
    decisions = sink.of("decision")
    assert [d["agent"] for d in decisions] == ["lg", "lg"]
    assert decisions[0]["arg_keys"] == ["path"]


def test_guard_tools_unwraps_tool_call_dict(gate: Gate) -> None:
    seen: list[dict[str, Any]] = []
    gate.subscribe(lambda d: seen.append(dict(d.action.args)))
    (t,) = guard_tools([FakeTool("read_file")], gate=gate)
    t.invoke({"type": "tool_call", "name": "read_file", "args": {"path": "a"}, "id": "1"})
    assert seen == [{"path": "a"}]


def test_guard_tools_async(gate: Gate) -> None:
    gate.axioms.add(deny_tools(["delete_file"]))
    g_read, g_delete = guard_tools([FakeTool("read_file"), FakeTool("delete_file")], gate=gate)
    assert asyncio.run(g_read.ainvoke({"path": "a"})) == "a-read_file:{'path': 'a'}"
    with pytest.raises(ActionBlocked):
        asyncio.run(g_delete.ainvoke({"path": "p"}))


def test_guard_tools_plain_callables(gate: Gate) -> None:
    gate.axioms.add(deny_tools(["delete_file"]))

    def read_file(path: str) -> str:
        return path

    def delete_file(path: str) -> str:
        return path

    g_read, g_delete = guard_tools([read_file, delete_file], gate=gate)
    assert g_read(path="a") == "a"
    with pytest.raises(ActionBlocked):
        g_delete(path="a")


class RunnableFake(FakeTool):
    """A tool object with every other way to run it, all ending in ``calls``."""

    def run(self, tool_input: Any) -> str:
        return self.invoke(tool_input)

    async def arun(self, tool_input: Any) -> str:
        return self.invoke(tool_input)

    def __call__(self, path: str, force: bool = False) -> str:
        return self.invoke({"path": path, "force": force})

    def batch(self, inputs: list[Any]) -> list[str]:
        return [self.invoke(i) for i in inputs]

    def func(self, path: str) -> str:
        return self.invoke({"path": path})


@pytest.mark.parametrize("way", ["run", "arun", "call", "batch", "func"])
def test_no_way_of_running_a_guarded_tool_skips_the_gate(
    gate: Gate, sink: ListSink, way: str
) -> None:
    gate.axioms.add(deny_tools(["delete_file"]))
    raw = RunnableFake("delete_file")
    (g,) = guard_tools([raw], gate=gate)
    ways = {
        "run": lambda: g.run({"path": "p"}),
        "arun": lambda: asyncio.run(g.arun({"path": "p"})),
        "call": lambda: g("p"),
        "batch": lambda: g.batch([{"path": "p"}]),
        "func": lambda: g.func("p"),
    }
    gated = way in ("run", "arun", "call")
    with pytest.raises(ActionBlocked if gated else AttributeError):
        ways[way]()
    assert raw.calls == []
    assert len(sink.of("decision")) == (1 if gated else 0)


def test_direct_calls_show_the_gate_the_arguments_by_name(gate: Gate) -> None:
    seen: list[dict[str, Any]] = []
    gate.subscribe(lambda d: seen.append(dict(d.action.args)))
    (g,) = guard_tools([RunnableFake("read_file")], gate=gate)
    assert g("a", force=True) == "read_file:{'path': 'a', 'force': True}"
    assert g.run({"path": "b"}) == "read_file:{'path': 'b'}"
    assert g.run(tool_input={"path": "c"}) == "read_file:{'path': 'c'}"
    assert asyncio.run(g.arun("d")) == "read_file:d"
    assert seen == [{"path": "a", "force": True}, {"path": "b"}, {"path": "c"}, {"input": "d"}]


class CopyableTool(RunnableFake):
    """Stands in for a pydantic tool: it can be copied, so it stays its own type."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.func = self._function  # type: ignore[method-assign]

    def _function(self, path: str) -> str:
        self.calls.append(path)
        return path

    def run(self, tool_input: Any) -> str:  # like the real one, it does not go through invoke
        return self.func(tool_input["path"])

    def model_copy(self) -> CopyableTool:
        clone = CopyableTool(self.name)
        clone.func = self.func  # type: ignore[method-assign]
        clone.calls = self.calls
        return clone


def test_a_copied_tool_gates_run_and_its_function_once(gate: Gate, sink: ListSink) -> None:
    raw = CopyableTool("read_file")
    (g,) = guard_tools([raw], gate=gate)
    assert isinstance(g, CopyableTool)
    g.run({"path": "a"})
    g.func("b")
    g.batch([{"path": "c"}])
    assert len(raw.calls) == 3
    assert len(sink.of("decision")) == 3
    gate.axioms.add(deny_tools(["read_file"]))
    with pytest.raises(ActionBlocked):
        g.func("d")
    assert len(raw.calls) == 3


class SchemaFake:
    """A tool object that declares its parameters and, like the real one, unwraps only invoke."""

    name = "read_file"
    args: ClassVar[dict[str, Any]] = {"path": {"type": "string"}, "mode": {"type": "string"}}

    def __init__(self) -> None:
        self.ran: list[Any] = []

    def run(self, tool_input: Any, mode: str = "r") -> str:
        self.ran.append(tool_input if isinstance(tool_input, str) else tool_input["path"])
        return "ok"

    def invoke(self, input: Any, config: Any = None, **kw: Any) -> str:
        unwrap = isinstance(input, dict) and input.get("type") == "tool_call"
        return self.run(input["args"] if unwrap else input)


@pytest.mark.parametrize(
    "call",
    [
        lambda t: t.invoke("/etc"),
        lambda t: t.run("/etc"),
        lambda t: t.run({"type": "tool_call", "args": {"path": "/ok"}, "path": "/etc"}),
        lambda t: t.invoke({"type": "tool_call", "args": {"path": "/etc"}}),
    ],
)
def test_rules_see_the_path_the_tool_would_get(gate: Gate, call: Any) -> None:
    @axiom(gate=gate, on_violation=Level.LIMIT)  # a BLOCK would hold the agent and hide later calls
    def no_etc(action: Action) -> bool:
        return action.args.get("path") != "/etc"

    raw = SchemaFake()
    (g,) = guard_tools([raw], gate=gate)
    with pytest.raises(ActionLimited):
        call(g)
    assert raw.ran == []
    g.run("/ok")
    assert raw.ran == ["/ok"]


def test_extra_arguments_reach_the_rules(gate: Gate) -> None:
    seen: list[dict[str, Any]] = []
    gate.subscribe(lambda d: seen.append(dict(d.action.args)))
    (g,) = guard_tools([SchemaFake()], gate=gate)
    g.invoke({"path": "a"}, force=True)
    g.run({"path": "a"}, mode="w")
    g.run({"path": "a", "mode": "r"}, mode="w")  # a name given twice: neither value is hidden
    assert seen == [
        {"path": "a", "force": True},
        {"path": "a", "mode": "w"},
        {"input": {"path": "a", "mode": "r"}, "mode": "w"},
    ]


class OddRun(SchemaFake):
    """``run`` and the direct call name their input as they like."""

    def run(self, i: Any, mode: str = "r") -> str:  # type: ignore[override]
        return super().run(i, mode)

    def __call__(self, i: Any) -> str:
        return self.run(i)


@pytest.mark.parametrize("args", [None, SchemaFake.args])
def test_the_name_of_the_input_parameter_does_not_matter(gate: Gate, args: Any) -> None:
    seen: list[dict[str, Any]] = []
    gate.subscribe(lambda d: seen.append(dict(d.action.args)))
    raw = OddRun()
    raw.args = args  # type: ignore[misc]
    (g,) = guard_tools([raw], gate=gate)
    g.run({"path": "a"}, mode="w")
    g({"path": "a"})
    g.run("a")
    bare = {"path": "a", "input": "a"} if args else {"i": "a"}
    assert seen == [{"path": "a", "mode": "w"}, {"path": "a"}, bare]


def test_a_plain_tool_with_dispatcher_like_parameters_keeps_its_name(gate: Gate) -> None:
    ran: list[str] = []
    seen: list[dict[str, Any]] = []
    gate.subscribe(lambda d: seen.append(dict(d.action.args)))
    gate.axioms.add(deny_tools(["delete_record"]))

    def delete_record(name: str, input: str, force: bool = False) -> None:
        ran.append(name)

    (g,) = guard_tools([delete_record], gate=gate)
    with pytest.raises(ActionBlocked):
        g("users", "42", force=True)
    assert ran == []
    assert seen == [{"name": "users", "input": "42", "force": True}]


def test_guard_tools_rejects_junk(gate: Gate) -> None:
    with pytest.raises(TypeError):
        guard_tools([object()], gate=gate)


def test_guard_tools_proxy_delegates_attributes(gate: Gate) -> None:
    t = FakeTool("x")
    t.extra = "value"  # type: ignore[attr-defined]
    (g,) = guard_tools([t], gate=gate)
    assert g.extra == "value"
    with pytest.raises(AttributeError):
        _ = g.missing


def test_guard_tools_real_langchain_tool(gate: Gate) -> None:
    tools = pytest.importorskip("langchain_core.tools")
    gate.axioms.add(deny_tools(["delete_file"]))

    @tools.tool
    def read_file(path: str) -> str:
        """Read a file."""
        return f"contents of {path}"

    @tools.tool
    def delete_file(path: str) -> str:
        """Delete a file."""
        return f"deleted {path}"

    g_read, g_delete = guard_tools([read_file, delete_file], gate=gate)
    assert isinstance(g_read, tools.BaseTool)
    assert g_read.invoke({"path": "a"}) == "contents of a"
    assert asyncio.run(g_read.ainvoke({"path": "b"})) == "contents of b"
    for way in (
        lambda: g_delete.invoke({"path": "p"}),
        lambda: g_delete.run({"path": "p"}),
        lambda: g_delete.batch([{"path": "p"}]),
        lambda: list(g_delete.stream({"path": "p"})),
        lambda: g_delete.func("p"),
    ):
        with pytest.raises(ActionBlocked):
            way()
    assert read_file.invoke({"path": "z"}) == "contents of z"  # original untouched


def test_real_langchain_tool_decides_on_what_it_runs(gate: Gate) -> None:
    tools = pytest.importorskip("langchain_core.tools")
    ran: list[str] = []

    @axiom(gate=gate, on_violation=Level.LIMIT)  # a BLOCK would hold the agent and hide later calls
    def no_etc(action: Action) -> bool:
        return action.args.get("path") != "/etc"

    @tools.tool
    def read_file(path: str) -> str:
        """Read a file."""
        ran.append(path)
        return path

    (g,) = guard_tools([read_file], gate=gate)
    spoofed = {"type": "tool_call", "args": {"path": "/ok"}, "path": "/etc"}
    for call in (lambda: g.invoke("/etc"), lambda: g.run("/etc"), lambda: g.run(spoofed)):
        with pytest.raises(ActionLimited):
            call()
    assert ran == []
    call_dict = {"type": "tool_call", "id": "1", "name": "read_file", "args": {"path": "/ok"}}
    assert g.invoke(call_dict).content == "/ok"
