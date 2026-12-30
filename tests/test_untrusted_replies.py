"""What a model server sends is data: no reply may widen a budget, skip a check or crash."""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from typing import Any

import pytest

from aeon.adapters import ToolBox
from aeon.adapters._common import text_of, total_tokens
from aeon.adapters.openai import record_usage
from aeon.agents import Agent, SqliteDb
from aeon.agents.guardrails import deny_pattern, max_length
from aeon.agents.models import Model
from aeon.agents.schema import unescaped
from aeon.agents.streaming import AnthropicAssembler, OpenAIAssembler
from aeon.axioms import Action, Gate, Level
from aeon.axioms.builtin import schema_check
from aeon.baseline import Budget, Monitor

KEY = "sk-" + "a" * 30


class Client:
    """A scripted Chat Completions client that keeps the messages it was sent."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.sent: list[Any] = []
        self.chat = self
        self.completions = self

    def create(self, **kw: Any) -> Any:
        self.sent.append(json.loads(json.dumps(kw["messages"])))
        return self.replies.pop(0)


def say(content: Any, *, usage: Any = None, **extra: Any) -> dict[str, Any]:
    message = {"role": "assistant", "content": content, **extra}
    return {"choices": [{"message": message}], "usage": usage}


def call(name: Any, args: str = "{}", call_id: str = "1") -> dict[str, Any]:
    return {"id": call_id, "function": {"name": name, "arguments": args}}


def gate(**kw: Any) -> Gate:
    return Gate(kw.pop("axioms", []), mode="enforce", **kw)


# -- usage -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"total_tokens": 12}, 12),
        ({"total_tokens": 0}, 0),
        ({"total_tokens": 12.0}, 12),
        ({"total_tokens": 11.2}, 12),
        ({"total_tokens": -5}, None),
        ({"total_tokens": True}, None),
        ({"total_tokens": math.nan}, None),
        ({"total_tokens": math.inf}, None),
        ({"total_tokens": "12"}, None),
        ({"total_tokens": 10**400}, 10**12),
        ({"prompt_tokens": 1e300, "completion_tokens": 1e300}, 10**12),
        ({"total_tokens": -5, "prompt_tokens": 7, "completion_tokens": 3}, 10),
        ({"total_tokens": 0, "prompt_tokens": 7, "completion_tokens": 3}, 10),
        ({"input_tokens": 7, "output_tokens": -3}, 7),
        ({}, None),
        (None, None),
    ],
)
def test_total_tokens_keeps_only_real_counts(usage: Any, expected: int | None) -> None:
    assert total_tokens(usage) == expected


def test_negative_usage_does_not_raise_the_token_budget() -> None:
    monitor = Monitor(Budget(max_tokens=1000))
    g = gate(monitor=monitor)
    record_usage({"usage": {"total_tokens": -(10**12)}}, g)
    record_usage({"usage": {"total_tokens": 1001}}, g)
    assert monitor.status()["agents"]["default"]["tokens_total"] == 1001
    assert not g.decide(Action("t")).allowed


def test_an_agent_run_after_negative_usage_still_meets_its_budget() -> None:
    ran: list[int] = []

    def act() -> str:
        """Act."""
        ran.append(1)
        return "ok"

    client = Client(
        say("hi", usage={"total_tokens": -(10**12)}),
        say(None, tool_calls=[call("act")], usage={"total_tokens": 5000}),
    )
    g = gate(monitor=Monitor(Budget(max_tokens=1000)))
    agent = Agent("m", client=client, gate=g, tools=[act])
    assert agent.run("one").tokens == 0
    assert agent.run("two").status == "paused"  # LIMIT: it waits for a person
    assert ran == []


def test_a_huge_count_does_not_keep_the_run_from_being_stored(tmp_path: Any) -> None:
    db = SqliteDb(tmp_path / "a.db")
    huge = {"prompt_tokens": 1e300, "completion_tokens": 1e300}
    client = Client(say(None, tool_calls=[call("x")], usage=huge), say("ok", usage=huge))
    agent = Agent("m", client=client, gate=gate(), db=db, session_id="s")
    assert agent.run("go").tokens == 2 * 10**12
    assert len(db.get_runs("s")) == 1


def test_streamed_messages_usage_counts_floats_and_keeps_the_last_real_count() -> None:
    asm = AnthropicAssembler()
    asm.add({"type": "message_start", "message": {"usage": {"input_tokens": 900.0}}})
    asm.add({"type": "message_delta", "delta": {}, "usage": {"output_tokens": 100.0}})
    asm.add({"type": "message_delta", "delta": {}, "usage": {"output_tokens": -5}})
    assert total_tokens(asm.reply()["usage"]) == 1000


@pytest.mark.parametrize("bad", [math.nan, -1e18])
def test_the_monitor_ignores_cost_that_is_negative_or_nan(
    bad: float, caplog: pytest.LogCaptureFixture
) -> None:
    monitor = Monitor(Budget(max_cost=1.0))
    with caplog.at_level(logging.WARNING, logger="aeon.baseline"):
        monitor.record_usage("a", cost=bad, tokens=-3)
        monitor.record(Action("t", agent="a"), latency_ms=1, error=False, cost=bad, tokens=-3)
    assert "cannot be negative or NaN" in caplog.text
    monitor.record_usage("a", cost=2.0)
    status = monitor.status()["agents"]["a"]
    assert (status["cost_total"], status["tokens_total"]) == (2.0, 0)
    assert monitor.finding("a") is not None


# -- content that is not a string --------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ("plain", "plain"),
        (None, ""),
        ([{"type": "text", "text": "a"}, {"type": "image_url"}, "b", {"text": None}], "ab"),
        ({"type": "text", "text": "a"}, "a"),
        (7, ""),
        ([["a"]], ""),
        ([{"type": "reasoning", "text": "hm"}, {"type": "output_text", "text": "a"}], "a"),
    ],
)
def test_text_of(content: Any, text: str) -> None:
    assert text_of(content) == text


@pytest.mark.parametrize(
    "rail", [deny_pattern("sk-"), max_length(10), lambda t: "x" * ("sk-" in t)]
)
def test_a_list_answer_goes_through_the_output_guardrails(rail: Any) -> None:
    client = Client(say([{"type": "text", "text": "sk"}, {"type": "text", "text": KEY[2:]}]))
    rails = [lambda t: rail(t) or None]
    run = Agent("m", client=client, gate=gate(), output_guardrails=rails).run("hi")
    assert run.stop_reason == "output_rejected"
    assert run.content is None
    assert KEY[2:] not in json.dumps(run.messages)


def test_a_list_answer_is_text_for_the_host_and_for_storage(tmp_path: Any) -> None:
    db = SqliteDb(tmp_path / "a.db")
    client = Client(say([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]))
    run = Agent("m", client=client, gate=gate(), db=db, session_id="s").run("hi")
    assert (run.content, run.text) == ("ab", "ab")
    assert db.get_runs("s")[0]["output"] == "ab"


def test_a_rejected_answer_is_not_left_in_another_field_of_the_message() -> None:
    client = Client(say(KEY, reasoning=f"I will say {KEY}", refusal=KEY))
    rails = [deny_pattern("sk-")]
    run = Agent("m", client=client, gate=gate(), output_guardrails=rails).run("hi")
    assert run.status == "stopped"
    assert KEY not in json.dumps(run.messages)


def test_streamed_list_content_is_text() -> None:
    asm = OpenAIAssembler()
    delta = {"content": [{"type": "text", "text": "a"}]}
    assert asm.add({"choices": [{"delta": delta}]}) == "a"
    assert asm.reply()["choices"][0]["message"]["content"] == "a"
    whole = {"object": "chat.completion", **say([{"type": "text", "text": "b"}])}
    assert OpenAIAssembler().add(whole) == "b"


# -- a shared tool box -------------------------------------------------------------------


def test_agents_that_share_a_toolbox_keep_their_own_memories(tmp_path: Any) -> None:
    box = ToolBox(gate=gate())
    dbs = [SqliteDb(tmp_path / "a.db"), SqliteDb(tmp_path / "b.db")]
    agents = []
    for db in dbs:
        client = Client(
            say(None, tool_calls=[call("update_user_memory", '{"memory": "likes tea"}')]),
            say("ok"),
        )
        agents.append(Agent("m", client=client, tools=box, db=db, enable_agentic_memory=True))
    agents[0].run("x", user_id="alice")
    assert [db.get_memories("alice") for db in dbs] == [["likes tea"], []]
    agents[1].run("x", user_id="bob")
    assert [db.get_memories("bob") for db in dbs] == [[], ["likes tea"]]


def test_an_agent_without_memory_does_not_write_into_anothers(tmp_path: Any) -> None:
    box, db, own = ToolBox(gate=gate()), SqliteDb(tmp_path / "a.db"), SqliteDb(tmp_path / "b.db")
    Agent("m", client=Client(), tools=box, db=db, enable_agentic_memory=True)
    client = Client(
        say(None, tool_calls=[call("update_user_memory", '{"memory": "likes tea"}')]), say("ok")
    )
    run = Agent("m", client=client, tools=box, db=own).run("x", user_id="alice")
    assert "nothing was saved" in str(run.tool_calls[0].result)
    assert db.get_memories("alice") == own.get_memories("alice") == []


# -- a tool name that is not a string ----------------------------------------------------


@pytest.mark.parametrize("name", [None, ["note"], {"a": 1}, 5, ["x" * 500]])
def test_a_bad_tool_name_is_an_error_for_the_model_not_for_the_run(name: Any) -> None:
    ran: list[int] = []

    def note() -> str:
        """Note."""
        ran.append(1)
        return "noted"

    client = Client(say(None, tool_calls=[call("note"), call(name, "{}", "2")]), say("done"))
    run = Agent("m", client=client, gate=gate(), tools=[note]).run("go")
    assert (run.status, run.content, ran) == ("completed", "done", [1])
    bad = run.tool_calls[1]
    assert bad.is_error and isinstance(bad.name, str) and len(bad.name) <= 64
    turn, *results = client.sent[1][-3:]
    assert all(isinstance(c["function"]["name"], str) for c in turn["tool_calls"])
    assert "must be a string" in results[1]["content"]


class MessagesClient(Client):
    """The same script behind ``client.messages.create``."""

    @property
    def messages(self) -> MessagesClient:
        return self


@pytest.mark.parametrize("name", [None, ["note"], 5])
def test_a_bad_tool_name_on_the_messages_api(name: Any) -> None:
    use = {"type": "tool_use", "id": "1", "name": name, "input": {}}
    client = MessagesClient({"content": [use]}, {"content": [{"type": "text", "text": "done"}]})
    run = Agent(Model("m", client, "anthropic"), gate=gate()).run("go")
    assert run.content == "done"
    turn, result = client.sent[1][-2:]
    assert isinstance(turn["content"][0]["name"], str)
    assert result["content"][0]["is_error"]


# -- escapes in a structured answer ------------------------------------------------------


@dataclass
class Answer:
    a: str


@pytest.mark.parametrize("schema", [{"type": "object"}, Answer])
@pytest.mark.parametrize("text", ['{"a": "\\u0073k-LEAK"}', '{"a": "s\\u006B-LEAK"}'])
def test_escapes_do_not_hide_text_from_the_output_guardrails(schema: Any, text: str) -> None:
    rails = [deny_pattern("sk-")]
    agent = Agent("m", client=Client(say(text)), output_schema=schema, output_guardrails=rails)
    run = agent.run("x")
    assert run.stop_reason == "output_rejected"
    assert run.content is None and run.text is None


def test_a_hidden_key_is_seen_too() -> None:
    client = Client(say('{"\\u0073k-LEAK": 1}'))
    rails = [deny_pattern("sk-")]
    agent = Agent("m", client=client, output_schema={}, output_guardrails=rails)
    assert agent.run("x").status == "stopped"


def test_a_guardrail_that_reads_json_still_can() -> None:
    def valid(text: str) -> str | None:
        json.loads(text)
        return None

    text = '{"a": "caf\\u00e9 \\"x\\" \\n \\u000a \\u0022 \\u005c \\ud83d\\ude00 \\/"}'
    client = Client(say(text))
    agent = Agent("m", client=client, output_schema={"type": "object"}, output_guardrails=[valid])
    assert agent.run("x").content == json.loads(text)


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        (r"\u0073k", "sk"),
        (r"\\u0073k", r"\\u0073k"),  # an escaped backslash, then plain text
        (r"\/a\n\"", r"/a\n\""),
        (r"\ud83d\ude00", "\U0001f600"),
        (r"\ud83d x", r"\ud83d x"),
        (r"\u000a\u0022\u005C", r"\u000a\u0022\u005C"),
        ("end\\", "end\\"),
    ],
)
def test_unescaped(raw: str, shown: str) -> None:
    assert unescaped(raw) == shown


# -- numbers that are not finite ---------------------------------------------------------


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("key", ["minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"])
def test_a_range_refuses_a_number_that_is_not_finite(key: str, value: float) -> None:
    schema = {"type": "object", "properties": {"amount": {key: 100}}}
    g = gate(axioms=[schema_check({"pay": schema})])
    decision = g.decide(Action("pay", {"amount": value}))
    assert decision.verdict is not Level.GO and not decision.allowed
    assert "not a finite number" in decision.reasons[0]


def test_without_a_range_a_number_that_is_not_finite_is_not_reported() -> None:
    schema = {"type": "object", "properties": {"amount": {"description": "any"}}}
    g = gate(axioms=[schema_check({"pay": schema})])
    assert g.decide(Action("pay", {"amount": math.inf})).allowed
