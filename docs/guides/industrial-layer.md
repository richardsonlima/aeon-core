# Industrial: a layer on your framework, or the whole stack

Teams that put LLM agents near equipment usually already have a framework: LangGraph or LangChain, the OpenAI or Anthropic SDK, Pydantic AI, LlamaIndex or their own loop. Æon does not ask you to replace it. The gate goes in front of the tools, where the agent's decision becomes a command, and the same plant rules apply whatever drives the conversation. If you start from scratch, Æon can also be the whole stack: agent loop, approvals, Safe State, audit log, campaigns and a control plane, with no third-party dependency in the core.

This guide runs both, end to end, on a simulated pumping station. It uses [`examples/plant_layer`](https://github.com/richardsonlima/aeon-core/tree/main/examples/plant_layer) and works with aeon-core 0.7.1 from PyPI.

## The plant policy

The station has one pump, one discharge valve and a tank. An agent can read the sensors and propose changes. Four rules in `plant_policy.py` decide on each change before it reaches the equipment:

| Rule | Verdict | What it stops |
|---|---|---|
| `pump_envelope` | BLOCK | pump speed outside 0..2900 rpm (the motor's rating) |
| `no_dead_heading` | BLOCK | closing the valve below 10 % while the pump runs |
| `step_needs_approval` | LIMIT | a speed change of more than 400 rpm in one step |
| `setpoint_in_plan` | LIMIT | a tank setpoint outside the approved plan (40..80 %) |

The rules read the plant state from memory only, so the decision path does no I/O. One gate and one audit log serve every integration below.

## 1. Run the five paths offline

```bash
git clone https://github.com/richardsonlima/aeon-core.git
cd aeon-core/examples/plant_layer
uv run --with aeon-core python main.py
```

Each path proposes the same three changes: 1800 rpm (a 300 rpm step, GO), 2300 rpm (a 500 rpm step, LIMIT) and 3200 rpm (above the rating, BLOCK):

```text
== Æon on its own (aeon.agents.Agent, no other framework)
-> set_pump_speed({"rpm": 1800})
   pump set to 1800 rpm
-> set_pump_speed({"rpm": 2300}) needs approval
   -- paused for the operator; approved
-> set_pump_speed({"rpm": 3200}) BLOCKED
   Æon blocked this action: 3200 rpm is outside 0..2900 rpm; a 900 rpm step is above 400 rpm
[stopped: safe_state]

== Any Python framework (aeon.axioms.enforce around the tool function)
   set_pump_speed(1800) -> pump set to 1800 rpm
   set_pump_speed(2300) -> LIMIT, waiting for an operator: a 500 rpm step is above 400 rpm
   set_pump_speed(3200) -> BLOCK: 3200 rpm is outside 0..2900 rpm

== OpenAI tool calls (aeon.adapters.openai.run_tool_calls)
== Anthropic tool use (aeon.adapters.anthropic.run_tool_uses)
== LangChain / LangGraph tools (aeon.adapters.guard_tools)
   ...

decisions: 16 allowed: 6 denied: 10
agents in Safe State: aeon-agent, anthropic-agent, any-framework, langgraph-agent, openai-agent
audit chain: intact
```

## 2. Æon as a layer on your framework

Your framework keeps the loop, the prompts and the model. You change one line where tools are handed over.

**LangGraph and LangChain.** `guard_tools` returns the same tool objects with a guarded `invoke`, so `ToolNode` and `isinstance` checks keep working ([guide](langgraph.md)):

```python
from langchain_core.tools import tool
from langgraph.prebuilt import ToolNode
from aeon.adapters import guard_tools

tools = guard_tools([tool(set_pump_speed), tool(set_valve)], gate=gate, agent="line-3")
node = ToolNode(tools, handle_tool_errors=True)  # a refusal goes back to the model as a ToolMessage
```

**OpenAI SDK, or any Chat Completions server** (vLLM, Ollama, OpenRouter, Groq). Hand the assistant message to the adapter; refusals come back as tool messages ([guide](openai.md)):

```python
from aeon.adapters import ToolBox
from aeon.adapters.openai import run_tool_calls, tool_specs

box = ToolBox(gate=gate, agent="line-3")
for fn in (read_sensors, set_pump_speed, set_valve, set_setpoint):
    box.tool(fn)
resp = client.chat.completions.create(model=..., messages=messages, tools=tool_specs(box))
messages += [resp.choices[0].message, *run_tool_calls(resp, box)]
```

**Anthropic SDK.** The same with `tool_use` blocks; refusals return `is_error=True` ([guide](anthropic.md)):

```python
from aeon.adapters.anthropic import run_tool_uses, tool_specs

msg = client.messages.create(model=..., messages=messages, tools=tool_specs(box), max_tokens=1024)
messages += [
    {"role": "assistant", "content": msg.content},
    {"role": "user", "content": run_tool_uses(msg, box)},
]
```

**Any framework that calls a Python function** (Pydantic AI, LlamaIndex, your own loop). Wrap the function with `enforce`; a refusal raises `ActionBlocked` (`ActionLimited` for a LIMIT), which you return to the model as text or let the framework report ([guide](plain-python.md)):

```python
from aeon.axioms import ActionBlocked, enforce

guarded = enforce(set_pump_speed, gate=gate, agent="line-3")


def set_speed(rpm: int) -> str:
    """Set the pump speed in rpm."""
    try:
        return guarded(rpm=rpm)
    except ActionBlocked as exc:
        return f"refused by the gate: {'; '.join(exc.decision.reasons)}"
```

**A stack that is not Python** (a Java or Node service, a SCADA gateway). Run the HTTP runtime and ask it before each command; in enforce mode honour `allowed: false` ([guide](runtime.md)):

```bash
aeon runtime start
curl -s -X POST localhost:8787/v1/actions/evaluate \
  -H "Authorization: Bearer $(cat .aeon/runtime.token)" -H 'content-type: application/json' \
  -d '{"tool":"set_pump_speed","args":{"rpm":3200},"agent":"line-3"}'
```

## 3. Check it inside the real frameworks

`frameworks_e2e.py` builds each framework's own objects and lets the framework call the tool: a compiled LangGraph graph with `ToolNode`, a Pydantic AI agent driven by `FunctionModel`, a LlamaIndex `FunctionTool`, and OpenAI and Anthropic SDK message types. No model and no network are used.

```bash
uv run --with aeon-core --with langchain-core --with langgraph --with pydantic-ai-slim \
    --with llama-index-core --with openai --with anthropic python frameworks_e2e.py
```

```text
PASS  LangGraph ToolNode: pump set to 1800 rpm | Error: ActionBlocked("Æon blocked 'set_pump_speed' (BLOCK): ...
PASS  Pydantic AI Agent: pump set to 1800 rpm | refused by the gate: 3200 rpm is outside 0..2900 rpm
PASS  LlamaIndex FunctionTool: pump set to 1800 rpm | BLOCK 3200 rpm is outside 0..2900 rpm
PASS  OpenAI SDK message: ... | pump set to 1800 rpm | Æon blocked this action: 3200 rpm is outside 0..2900 rpm
PASS  Anthropic SDK message: pump set to 1800 rpm | Æon blocked this action: 3200 rpm is outside 0..2900 rpm

5 passed, 0 failed, 0 skipped; audit chain intact
```

Each check also asserts that the refused command never reached the plant (the pump stays at 1800 rpm). A framework that is not installed is reported as `SKIP`.

## 4. Æon as the whole stack

Without another framework, `aeon.agents` runs the loop and everything around it. What each choice gives you:

| | Layer on your framework | Æon on its own |
|---|---|---|
| Gate on every tool call, four verdicts | yes | yes |
| Safe State, kill switch | yes | yes |
| Hash-chained audit log, `aeon audit verify` | yes | yes |
| Human approval for LIMIT | your framework asks, then calls with `approved=True` (`ToolBox.call`) or `continue_run` | built in: the run pauses, `continue_run(approve=...)` resumes |
| Agent loop, sessions, memory | your framework | `Agent`, `SqliteDb`, session state |
| Token streaming, fallback models, guardrails | your framework | built in ([Build an agent](agents.md)) |
| Teams and workflows | your framework | `Team`, `Workflow` |
| Chaos campaigns against the agent | yes, on the simulated agent | yes |
| HTTP runtime and control plane | yes | yes |
| Third-party dependencies in the core | your framework's | none |

A minimal plant operator on Æon alone:

```python
from aeon.agents import Agent
from plant_policy import TOOLS, build_gate

agent = Agent(
    "ollama:qwen2.5:7b",
    list(TOOLS),
    name="line-3",
    gate=build_gate(),
    instructions="You operate a pumping station. Change speed in small steps.",
)
agent.cli_app()  # a terminal chat; LIMIT calls are asked at the prompt
```

## 5. Test the agent with controlled faults

Before an agent goes near equipment, run a campaign: faults are injected into the simulated agent with control runs, and the report gives detection and false positives with confidence intervals ([guide](campaigns.md)).

```bash
uv run --with aeon-core aeon chaos run "poisoned output" --runs 10 --controls 10
uv run --with aeon-core aeon report
```

## What this does not cover

- **The plant is simulated.** The example shows the integration and the verdicts, not the behaviour of real equipment.
- **Æon is not certified to any standard** and is not a safety PLC or a safety instrumented system. It sits in front of supervisory commands an agent proposes; protection functions stay in their own certified layer. See [What the gate does not guarantee](../kb/what-it-does-not-guarantee.md).
- **No hard real-time bound is claimed.** Measured latency is in the [benchmarks](../evidence/benchmarks.md), with the machine it was measured on.
- **The rules see the arguments and the state you give them.** A rule that reads plant state needs that state to be current; keep it in memory and update it from your data path, not from the decision path.
