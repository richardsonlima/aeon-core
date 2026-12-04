r"""The plant policy inside real frameworks and SDK types, without a model or network.

Each check builds the framework's own objects, lets the framework call the tool, and
asserts the gate's verdict: GO runs, LIMIT and BLOCK do not touch the plant.

    uv run --with aeon-core --with langchain-core --with langgraph --with pydantic-ai-slim \\
        --with llama-index-core --with openai --with anthropic python frameworks_e2e.py

A framework that is not installed is reported as SKIP.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from plant_policy import PLANT, TOOLS, Plant, build_gate, set_pump_speed

from aeon.adapters import ToolBox, guard_tools
from aeon.axioms import ActionBlocked, enforce

GATE = build_gate()
results: list[str] = []


def report(name: str, ok: bool | None, detail: str) -> None:
    tag = "SKIP" if ok is None else ("PASS" if ok else "FAIL")
    results.append(tag)
    print(f"{tag}  {name}: {detail}")


def fresh() -> None:
    PLANT.__dict__.update(Plant().__dict__)


def langgraph_toolnode() -> None:
    try:
        from langchain_core.messages import AIMessage
        from langchain_core.tools import tool
        from langgraph.graph import END, START, MessagesState, StateGraph
        from langgraph.prebuilt import ToolNode
    except ImportError:
        return report("LangGraph ToolNode", None, "pip install langchain-core langgraph")
    fresh()
    (guarded,) = guard_tools([tool(set_pump_speed)], gate=GATE, agent="langgraph")
    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode([guarded], handle_tool_errors=True))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    calls = [{"name": "set_pump_speed", "args": {"rpm": r}, "id": str(r)} for r in (1800, 3200)]
    out = graph.compile().invoke({"messages": [AIMessage(content="", tool_calls=calls)]})
    texts = [m.content for m in out["messages"][1:]]
    ok = "pump set to 1800" in texts[0] and "outside" in texts[1] and PLANT.pump_rpm == 1800
    report("LangGraph ToolNode", ok, " | ".join(t[:60] for t in texts))


def pydantic_ai_agent() -> None:
    try:
        from pydantic_ai import Agent
        from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
        from pydantic_ai.models.function import FunctionModel
    except ImportError:
        return report("Pydantic AI Agent", None, "pip install pydantic-ai-slim")
    fresh()
    guarded = enforce(set_pump_speed, gate=GATE, agent="pydantic-ai")

    def safe_speed(rpm: int) -> str:
        """Set the pump speed in rpm (checked by the gate)."""
        try:
            return guarded(rpm=rpm)
        except ActionBlocked as exc:
            return f"refused by the gate: {'; '.join(exc.decision.reasons)}"

    def model(messages, info):  # scripted: two tool calls, then an answer
        n = sum(
            1 for m in messages for p in getattr(m, "parts", []) if p.part_kind == "tool-return"
        )
        if n == 0:
            return ModelResponse(
                parts=[
                    ToolCallPart("safe_speed", {"rpm": 1800}),
                    ToolCallPart("safe_speed", {"rpm": 3200}),
                ]
            )
        return ModelResponse(parts=[TextPart("done")])

    agent = Agent(FunctionModel(model), tools=[safe_speed])
    res = agent.run_sync("raise the pump")
    returns = [
        p.content
        for m in res.all_messages()
        for p in getattr(m, "parts", [])
        if p.part_kind == "tool-return"
    ]
    ok = (
        any("1800" in r for r in returns)
        and any("refused" in r for r in returns)
        and PLANT.pump_rpm == 1800
    )
    report("Pydantic AI Agent", ok, " | ".join(r[:60] for r in returns))


def llamaindex_tool() -> None:
    try:
        from llama_index.core.tools import FunctionTool
    except ImportError:
        return report("LlamaIndex FunctionTool", None, "pip install llama-index-core")
    fresh()
    t = FunctionTool.from_defaults(fn=enforce(set_pump_speed, gate=GATE, agent="llamaindex"))
    first = str(t.call(rpm=1800))
    try:
        t.call(rpm=3200)
        second = "ran"
    except ActionBlocked as exc:
        second = f"BLOCK {exc.decision.reasons[0]}"
    ok = "1800" in first and second.startswith("BLOCK") and PLANT.pump_rpm == 1800
    report("LlamaIndex FunctionTool", ok, f"{first} | {second}")


def _box(agent: str) -> ToolBox:
    box = ToolBox(gate=GATE, agent=agent)
    for fn in TOOLS:
        box.tool(fn)
    return box


def openai_types() -> None:
    try:
        from openai.types.chat import ChatCompletionMessage
    except ImportError:
        return report("OpenAI SDK message", None, "pip install openai")
    from aeon.adapters.openai import run_tool_calls, tool_specs

    fresh()
    msg = ChatCompletionMessage.model_validate(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": str(r),
                    "type": "function",
                    "function": {"name": "set_pump_speed", "arguments": f'{{"rpm": {r}}}'},
                }
                for r in (1800, 3200)
            ],
        }
    )
    box = _box("openai-sdk")
    out = run_tool_calls(msg, box)
    names = [s["function"]["name"] for s in tool_specs(box)]
    ok = "1800" in out[0]["content"] and "blocked" in out[1]["content"] and PLANT.pump_rpm == 1800
    report(
        "OpenAI SDK message", ok, f"specs {names} | " + " | ".join(o["content"][:50] for o in out)
    )


def anthropic_types() -> None:
    try:
        from anthropic.types import Message
    except ImportError:
        return report("Anthropic SDK message", None, "pip install anthropic")
    from aeon.adapters.anthropic import run_tool_uses

    fresh()
    msg = Message.model_validate(
        {
            "id": "m",
            "type": "message",
            "role": "assistant",
            "model": "any",
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "content": [
                {"type": "tool_use", "id": str(r), "name": "set_pump_speed", "input": {"rpm": r}}
                for r in (1800, 3200)
            ],
        }
    )
    out = run_tool_uses(msg, _box("anthropic-sdk"))
    ok = not out[0]["is_error"] and out[1]["is_error"] and PLANT.pump_rpm == 1800
    report("Anthropic SDK message", ok, " | ".join(o["content"][:50] for o in out))


if __name__ == "__main__":
    import os

    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
    for check in (
        langgraph_toolnode,
        pydantic_ai_agent,
        llamaindex_tool,
        openai_types,
        anthropic_types,
    ):
        try:
            check()
        except Exception as exc:  # report and keep going
            report(check.__name__, False, f"{type(exc).__name__}: {exc}")
    assert GATE.audit is not None
    GATE.audit.flush(5)
    print(
        f"\n{results.count('PASS')} passed, {results.count('FAIL')} failed, "
        f"{results.count('SKIP')} skipped; audit chain "
        f"{'intact' if GATE.audit.verify().ok else 'BROKEN'}"
    )
    sys.exit(1 if "FAIL" in results else 0)
