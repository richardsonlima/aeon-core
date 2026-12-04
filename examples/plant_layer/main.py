"""One plant policy, five ways in: the same gate behind each integration path.

An agent proposes the same three pump changes through each path:

    1800 rpm  a 300 rpm step                  GO     runs
    2300 rpm  a 500 rpm step                  LIMIT  runs only with an operator's approval
    3200 rpm  above the motor rating          BLOCK  refused; that agent enters Safe State

Paths: Æon on its own (the agent SDK), any Python framework (enforce), the OpenAI tool
calling format, the Anthropic tool use format and LangChain or LangGraph tools. All of
them write to one audit log, which is verified at the end. Offline: no model, no network.

    python main.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from plant_policy import PLANT, TOOLS, Plant, build_gate, set_pump_speed

from aeon.adapters import ToolBox, guard_tools
from aeon.adapters.anthropic import run_tool_uses
from aeon.adapters.openai import run_tool_calls
from aeon.agents import Agent
from aeon.axioms import ActionBlocked, ActionLimited, enforce

GATE = build_gate()
PROPOSALS = (1800, 2300, 3200)


def fresh_plant() -> None:
    PLANT.__dict__.update(Plant().__dict__)


def show(path: str) -> None:
    fresh_plant()
    print(f"\n== {path}")


def line(rpm: int, outcome: str) -> None:
    print(f"   set_pump_speed({rpm}) -> {outcome}")


# 1. Æon on its own: the agent SDK runs the loop, asks for approvals, holds Safe State.
def aeon_only() -> None:
    show("Æon on its own (aeon.agents.Agent, no other framework)")

    def call(rpm: int) -> dict[str, Any]:
        tc = {
            "id": f"c{rpm}",
            "type": "function",
            "function": {"name": "set_pump_speed", "arguments": json.dumps({"rpm": rpm})},
        }
        return {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [tc]}}]
        }

    replies = iter(
        [call(r) for r in PROPOSALS[:2]]
        + [
            {"choices": [{"message": {"role": "assistant", "content": "Pump at 2300 rpm."}}]},
            call(PROPOSALS[2]),
            {"choices": [{"message": {"role": "assistant", "content": "Refused."}}]},
        ]
    )
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_: next(replies)))
    )
    agent = Agent(
        "scripted-model",
        list(TOOLS),
        client=client,
        name="aeon-agent",
        gate=GATE,
        instructions="You operate a pumping station.",
    )
    run = agent.print_response("Raise the pump to 2300 rpm in steps.")
    if run.status == "paused":
        print("   -- paused for the operator; approved")
        run = agent.continue_run(run, approve=True)
        print("  ", run.content)
    agent.print_response("Now go to 3200 rpm.")
    print("   Safe State:", "aeon-agent" in GATE.safe_states())


# 2. Any Python framework that calls plain functions (CrewAI, LlamaIndex, Pydantic AI,
#    AutoGen, Semantic Kernel, your own loop): wrap the function, keep the framework.
def any_framework() -> None:
    show("Any Python framework (aeon.axioms.enforce around the tool function)")
    guarded = enforce(set_pump_speed, gate=GATE, agent="any-framework")
    for rpm in PROPOSALS:
        try:
            line(rpm, guarded(rpm=rpm))
        except ActionLimited as exc:
            line(rpm, f"LIMIT, waiting for an operator: {exc.decision.reasons[0]}")
        except ActionBlocked as exc:
            line(rpm, f"BLOCK: {exc.decision.reasons[0]}")


def _box(agent: str) -> ToolBox:
    box = ToolBox(gate=GATE, agent=agent)
    for fn in TOOLS:
        box.tool(fn)
    return box


# 3. The OpenAI tool calling format (openai SDK, or any Chat Completions server: vLLM,
#    Ollama, OpenRouter, Groq). Denied calls go back to the model as tool messages.
def openai_format() -> None:
    show("OpenAI tool calls (aeon.adapters.openai.run_tool_calls)")
    calls = [
        {
            "id": f"c{r}",
            "type": "function",
            "function": {"name": "set_pump_speed", "arguments": json.dumps({"rpm": r})},
        }
        for r in PROPOSALS
    ]
    for rpm, msg in zip(
        PROPOSALS, run_tool_calls({"tool_calls": calls}, _box("openai-agent")), strict=False
    ):
        line(rpm, msg["content"])


# 4. The Anthropic tool use format (anthropic SDK). Denied calls return is_error=True.
def anthropic_format() -> None:
    show("Anthropic tool use (aeon.adapters.anthropic.run_tool_uses)")
    blocks = [
        {"type": "tool_use", "id": f"t{r}", "name": "set_pump_speed", "input": {"rpm": r}}
        for r in PROPOSALS
    ]
    results = run_tool_uses({"content": blocks}, _box("anthropic-agent"))
    for rpm, res in zip(PROPOSALS, results, strict=False):
        line(rpm, f"is_error={res['is_error']} {res['content']}")


# 5. LangChain tools and LangGraph's ToolNode: guard_tools keeps them real tool objects.
def langchain_tools() -> None:
    show("LangChain / LangGraph tools (aeon.adapters.guard_tools)")
    try:
        from langchain_core.tools import tool

        lc_tool = tool(set_pump_speed)
        kind = "langchain_core @tool"
    except ImportError:  # same interface without the dependency: name + invoke()
        lc_tool = SimpleNamespace(
            name="set_pump_speed", invoke=lambda args, config=None: set_pump_speed(**args)
        )
        kind = "a stand-in with the same name + invoke() interface"
    print(f"   ({kind})")
    (guarded,) = guard_tools([lc_tool], gate=GATE, agent="langgraph-agent")
    for rpm in PROPOSALS:
        try:
            line(rpm, guarded.invoke({"rpm": rpm}))
        except ActionBlocked as exc:  # ActionLimited is a subclass
            line(rpm, f"{exc.decision.verdict.name}: {exc.decision.reasons[0]}")


if __name__ == "__main__":
    for path in (aeon_only, any_framework, openai_format, anthropic_format, langchain_tools):
        path()
    assert GATE.audit is not None
    GATE.audit.flush(5)
    c = GATE.counters
    print(f"\ndecisions: {c['decisions']} allowed: {c['allowed']} denied: {c['denied']}")
    print("agents in Safe State:", ", ".join(sorted(GATE.safe_states())))
    print("audit chain:", "intact" if GATE.audit.verify().ok else "BROKEN")
