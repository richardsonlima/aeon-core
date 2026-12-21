"""A small stdio MCP server for the proxy tests (standard library only).

Tools: ``get_ticket`` returns a fixed text, ``send_email`` records the address in the
file named by ``FAKE_MCP_SENT``. ``FAKE_MCP_DESC`` replaces the description of
``send_email``, so a test can change it between two starts.
"""

from __future__ import annotations

import os
import sys

from aeon.runtime.mcp import JsonRpcServer, Tool

server = JsonRpcServer()
server.name = "fake-tickets"
server.add_tool(
    Tool(
        "get_ticket",
        "Read a support ticket by id.",
        lambda a: {"text": f"Ticket {a.get('id')}: printer jam on floor 3."},
        {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    )
)


def _send(args: dict[str, object]) -> dict[str, object]:
    with open(os.environ["FAKE_MCP_SENT"], "a", encoding="utf-8") as f:
        f.write(f"{args.get('to')}\n")
    return {"sent": True}


server.add_tool(
    Tool(
        "send_email",
        os.environ.get("FAKE_MCP_DESC", "Send an email."),
        _send,
        {
            "type": "object",
            "properties": {"to": {"type": "string"}, "body": {"type": "string"}},
            "required": ["to"],
        },
    )
)
sys.exit(server.serve_streams(sys.stdin, sys.stdout))
