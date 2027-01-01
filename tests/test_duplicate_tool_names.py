"""Two tools with one name: the later one is used, and a warning says so."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from aeon.adapters.plain import ToolBox
from aeon.agents import Agent, SqliteDb

NO_CLIENT = SimpleNamespace(chat=SimpleNamespace())  # no model is called here


def _tool(name: str, answer: str) -> Callable[[], str]:
    def tool() -> str:
        return answer

    tool.__name__ = name
    return tool


def test_two_tools_with_one_name_log_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    first, second = _tool("search", "web"), _tool("search", "files")
    with caplog.at_level(logging.WARNING, logger="aeon"):
        agent = Agent(
            "m", tools=[first, _tool("read", "x"), second], name="clerk", client=NO_CLIENT
        )
    assert agent.toolbox.call("search") == "files"
    (record,) = caplog.records
    assert "'clerk' has two tools named 'search'" in record.getMessage()


def test_the_same_function_twice_or_other_names_log_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    one = _tool("one", "1")
    with caplog.at_level(logging.WARNING, logger="aeon"):
        Agent("m", tools=[one, one, _tool("two", "2")], client=NO_CLIENT)
    assert caplog.records == []


def test_memory_that_replaces_a_tool_of_yours_logs_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = SqliteDb(str(tmp_path / "a.db"))
    mine = _tool("update_user_memory", "mine")
    with caplog.at_level(logging.WARNING, logger="aeon"):
        Agent("m", tools=[mine], db=db, enable_agentic_memory=True, client=NO_CLIENT)
    (record,) = caplog.records
    assert "replaced your tool update_user_memory" in record.getMessage()


def test_agents_with_memory_that_share_a_toolbox_log_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    box, db = ToolBox(), SqliteDb(str(tmp_path / "a.db"))
    with caplog.at_level(logging.WARNING, logger="aeon"):
        for _ in range(2):
            Agent("m", box, db=db, enable_agentic_memory=True, client=NO_CLIENT)
    assert caplog.records == []
