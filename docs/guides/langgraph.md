# Wrap a LangGraph agent

`guard_tools` wraps tool objects (anything with `name` and `invoke` or `ainvoke`) so every call passes the gate. Nothing from `langchain` is imported by Æon.

```python
from langchain_core.tools import tool
from langgraph.prebuilt import ToolNode, create_react_agent

from aeon.adapters import guard_tools


@tool
def read_file(path: str) -> str:
    """Read a text file."""
    ...


@tool
def delete_file(path: str) -> str:
    """Delete a file."""
    ...


tools = guard_tools([read_file, delete_file], gate=gate, agent="my-agent")
agent = create_react_agent(model, tools)
# or: ToolNode(tools, handle_tool_errors=True)
```

- A denied call raises `ActionBlocked` and the tool body never runs.
- LangChain tools (`BaseTool`) come back as copies with guarded `invoke`, `ainvoke`, `run`, `arun` and function, so they are still `BaseTool` instances and `ToolNode` keeps working. `batch` and `stream` go through those.
- Up to 0.8.0 only `invoke` and `ainvoke` are guarded: `run`, a direct call and the tool's `func` skip the gate. The rest is in `main`, not on PyPI yet. `ToolNode` uses `invoke`, so it is guarded in every version.
- On any other tool object, `batch`, `stream`, `func`, and methods that build another runnable (`bind`, `with_retry`, `pipe`), raise `AttributeError`, because they would run the original without the gate.
- With `handle_tool_errors=True`, the node turns `ActionBlocked` into a tool message the model can read. Without it the exception propagates out of the graph.
- When the tool's `args_schema` gives a parameter an alias, the tool also accepts the value under the alias, and a model can send it that way. Rules see the value under the alias and under the parameter's own name; if one call has both, the name carries the value the tool will use. Up to 0.8.0 only the alias is shown, so a rule on `path` misses a value sent as `p`.
- Plain callables are wrapped with `enforce` and keep their own name.

Runnable with a scripted fake model: `python examples/langgraph_agent/main.py`.

The test suite exercises this adapter with test doubles that have the same `name` and `invoke` shape, and with `langchain_core` tools when that package is installed. CI also runs a compiled graph with a `ToolNode`, with scripted model messages.
