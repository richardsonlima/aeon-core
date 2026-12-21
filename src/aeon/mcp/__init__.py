"""Gate the tools of a third-party MCP server and pin what each tool says about itself.

>>> from aeon.mcp import GatedMcp, PinStore
>>> pins = PinStore.load("aeon-mcp.lock.json")  # doctest: +SKIP
>>> mcp = GatedMcp(session, server="files", pins=pins)  # doctest: +SKIP
>>> await mcp.refresh()  # doctest: +SKIP
>>> agent = Agent("openrouter:openai/gpt-4o-mini", tools=mcp.tools())  # doctest: +SKIP

Standard library only: the ``mcp`` package is never imported, so any client session with
``list_tools()`` and ``call_tool(name, arguments)`` works.
"""

from aeon.mcp._client import MAX_TOOLS, GatedMcp, McpSession
from aeon.mcp._pins import PinChange, PinStore, ToolDefinitionError, ToolPin, tool_digest

__all__ = [
    "MAX_TOOLS",
    "GatedMcp",
    "McpSession",
    "PinChange",
    "PinStore",
    "ToolDefinitionError",
    "ToolPin",
    "tool_digest",
]
