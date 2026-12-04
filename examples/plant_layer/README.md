# Plant layer example

One plant policy (a simulated pumping station: speed envelope, dead-heading, step size, setpoint plan) behind five integration paths, all writing to one audit log:

1. Æon on its own: `aeon.agents.Agent` runs the loop, asks for approvals and holds Safe State.
2. Any Python framework: `aeon.axioms.enforce` around the tool function.
3. OpenAI tool calls: `aeon.adapters.openai.run_tool_calls`.
4. Anthropic tool use: `aeon.adapters.anthropic.run_tool_uses`.
5. LangChain and LangGraph tools: `aeon.adapters.guard_tools`.

```bash
python main.py              # offline, no model, no network
uv run --with aeon-core --with langchain-core --with langgraph --with pydantic-ai-slim \
    --with llama-index-core --with openai --with anthropic python frameworks_e2e.py
```

`frameworks_e2e.py` builds each framework's own objects (a LangGraph graph with `ToolNode`, a Pydantic AI agent, a LlamaIndex `FunctionTool`, OpenAI and Anthropic SDK messages) and checks that GO runs and BLOCK never reaches the plant. The walkthrough is in the [industrial guide](https://www.richardsonlima.com.br/aeon/docs/guides/industrial-layer/).
