"""Tests for token streaming: assembly, gate on complete arguments, fallback, kill-switch."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from aeon.agents import Agent, Model, ProviderError, RunEvent
from aeon.agents.clients import EventStream
from aeon.agents.streaming import AnthropicAssembler, OpenAIAssembler
from aeon.axioms import Gate
from aeon.axioms.builtin import deny_tools, require_approval
from tests.test_agent_sdk import Script, call, delete_file, read_file, say


def chunks(reply: dict[str, Any], *, usage: bool = True) -> list[dict[str, Any]]:
    """A non-streamed Chat Completions reply cut into stream chunks."""
    msg = reply["choices"][0]["message"]
    out: list[dict[str, Any]] = [{"choices": [{"delta": {"role": "assistant"}}]}]
    text = msg.get("content") or ""
    out += [{"choices": [{"delta": {"content": text[i : i + 3]}}]} for i in range(0, len(text), 3)]
    for index, tc in enumerate(msg.get("tool_calls") or []):
        args = tc["function"]["arguments"]
        head = {"index": index, "id": tc["id"], "function": {"name": tc["function"]["name"]}}
        out.append({"choices": [{"delta": {"tool_calls": [head]}}]})
        for i in range(0, len(args), 4):
            part = {"index": index, "function": {"arguments": args[i : i + 4]}}
            out.append({"choices": [{"delta": {"tool_calls": [part]}}]})
    out.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
    if usage:
        out.append({"choices": [], "usage": {"total_tokens": 7}})
    return out


class Closable:
    """A sync stream that records whether it was closed."""

    def __init__(self, items: list[Any], before: Any = None) -> None:
        self.items = iter(items)
        self.before = before  # called before each chunk after the first
        self.closed = False
        self.served = 0

    def __iter__(self) -> Iterator[Any]:
        return self

    def __next__(self) -> Any:
        if self.served and self.before is not None:
            self.before(self.served)
        self.served += 1
        return next(self.items)

    def close(self) -> None:
        self.closed = True


class StreamScript(Script):
    """Replays replies as chunk streams when ``stream=True``."""

    def __init__(self, *replies: Any, usage: bool = True, before: Any = None) -> None:
        super().__init__(*replies)
        self.usage = usage
        self.before = before
        self.streams: list[Closable] = []

    def create(self, **kw: Any) -> Any:
        reply = super().create(**kw)
        if not kw.get("stream"):
            return reply
        stream = Closable(chunks(reply, usage=self.usage), self.before)
        self.streams.append(stream)
        return stream


def agent(client: Any, **kw: Any) -> Agent:
    kw.setdefault("gate", Gate(mode="enforce"))
    return Agent(Model("m", client, "openai", kw.pop("provider", None)), **kw)


def events(a: Agent, prompt: str = "go", **kw: Any) -> list[Any]:
    return list(a.run(prompt, stream=True, stream_tokens=True, **kw))


def test_deltas_add_up_to_the_answer_and_the_stream_closes() -> None:
    client = StreamScript(say("The weather in Lisbon is clear and warm today."))
    evs = events(agent(client))
    kinds = [e.event for e in evs]
    deltas = [e.data["delta"] for e in evs if e.event is RunEvent.run_content]
    run = evs[-1].run
    assert "".join(deltas) == run.content == "The weather in Lisbon is clear and warm today."
    assert 1 <= len(deltas) < 16  # batched, not one event per 3-char chunk
    start = kinds.index(RunEvent.model_request_started)
    assert start < kinds.index(RunEvent.run_content) < kinds.index(RunEvent.model_request_completed)
    assert run.tokens == 7 and run.estimated_tokens == 0
    assert client.requests[0]["stream"] is True and client.streams[0].closed


def test_the_gate_sees_only_the_whole_arguments() -> None:
    gate = Gate(mode="enforce")
    seen: list[dict[str, Any]] = []
    decide = gate.decide

    def spy(action: Any) -> Any:
        seen.append(dict(action.args))
        return decide(action)

    gate.decide = spy  # type: ignore[method-assign]
    client = StreamScript(call("read_file", {"path": "notes/today.txt"}), say("done"))
    run = events(agent(client, tools=[read_file], gate=gate))[-1].run
    assert run.tool_calls[0].args == {"path": "notes/today.txt"}
    assert seen == [{"path": "notes/today.txt"}]  # one decision, on the whole arguments
    blocked = StreamScript(call("delete_file", {"path": "/"}))
    gate = Gate([deny_tools(["delete_file"], unless_approved=False)], mode="enforce")
    stopped = events(agent(blocked, tools=[delete_file], gate=gate))[-1].run
    assert stopped.tool_calls[0].blocked


def test_stream_tokens_needs_stream() -> None:
    a = agent(StreamScript(say("x")))
    with pytest.raises(ValueError, match="stream=True"):
        a.run("go", stream_tokens=True)
    with pytest.raises(ValueError, match="stream=True"):
        a.arun("go", stream_tokens=True)


def test_no_deltas_with_output_guardrails_or_a_schema() -> None:
    guarded = agent(StreamScript(say("my key is sk-123")), output_guardrails=[lambda t: "key"])
    evs = events(guarded)
    assert not [e for e in evs if e.event is RunEvent.run_content]
    assert evs[-1].run.stop_reason == "output_rejected"
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
    typed = agent(StreamScript(say('{"a": 1}')), output_schema=schema)
    evs = events(typed)
    assert not [e for e in evs if e.event is RunEvent.run_content]
    assert evs[-1].run.content == {"a": 1}


def test_missing_usage_is_estimated_and_budgeted() -> None:
    run = events(agent(StreamScript(say("hello there"), usage=False)))[-1].run
    assert run.estimated_tokens > 0 and run.tokens == run.estimated_tokens


def test_stream_options_only_for_providers_that_take_them() -> None:
    routed = StreamScript(say("a"))
    events(agent(routed, provider="openrouter"))
    assert routed.requests[0]["stream_options"] == {"include_usage": True}
    local = StreamScript(say("a"))
    events(agent(local, provider="ollama"))
    assert "stream_options" not in local.requests[0]


def test_an_error_before_the_first_chunk_falls_back() -> None:
    class FailsFirst(Script):
        def create(self, **kw: Any) -> Any:
            def broken() -> Iterator[Any]:
                raise ProviderError("overloaded", 529)
                yield  # pragma: no cover

            return broken()

    second = StreamScript(say("from b"))
    a = Agent(Model("a", FailsFirst(), "openai"), fallback_models=[Model("b", second, "openai")],
              gate=Gate())  # fmt: skip
    evs = events(a)
    assert evs[-1].run.content == "from b" and evs[-1].run.model == "b"
    assert RunEvent.model_fallback in [e.event for e in evs]


def test_an_error_mid_stream_raises_without_falling_back() -> None:
    def boom(served: int) -> None:
        if served == 2:
            raise ProviderError("connection reset", None)

    second = StreamScript(say("from b"))
    a = Agent(Model("a", StreamScript(say("partial answer here"), before=boom), "openai"),
              fallback_models=[Model("b", second, "openai")], gate=Gate())  # fmt: skip
    with pytest.raises(ProviderError, match="reset"):
        events(a)
    assert second.requests == []


def test_the_kill_switch_stops_reading_and_drops_the_partial_turn() -> None:
    gate = Gate(mode="enforce")

    def engage(served: int) -> None:
        if served == 2:
            gate.engage_kill_switch("operator")

    client = StreamScript(call("read_file", {"path": "a-long-path.txt"}), before=engage)
    run = events(agent(client, tools=[read_file], gate=gate))[-1].run
    assert run.stop_reason == "kill_switch" and run.tool_calls == []
    assert [m for m in run.messages if m.get("role") == "assistant"] == []
    assert client.streams[0].closed


def test_a_client_that_ignores_stream_still_works() -> None:
    class Plain(Script):
        def create(self, **kw: Any) -> Any:
            return super().create(**kw)  # a whole reply even with stream=True

    evs = events(agent(Plain(say("whole answer"))))
    assert evs[-1].run.content == "whole answer"
    assert [e.data["delta"] for e in evs if e.event is RunEvent.run_content] == ["whole answer"]


def test_arun_streams_from_an_async_client() -> None:
    class AsyncStream(Script):
        async def create(self, **kw: Any) -> Any:  # type: ignore[override]
            reply = super().create(**kw)

            async def gen() -> Any:
                for c in chunks(reply):
                    await asyncio.sleep(0)
                    yield c

            return gen()

    a = agent(AsyncStream(call("read_file", {"path": "x"}), say("async answer")), tools=[read_file])

    async def go() -> list[Any]:
        return [e async for e in a.arun("go", stream=True, stream_tokens=True)]

    evs = asyncio.run(go())
    assert evs[-1].run.content == "async answer"
    assert evs[-1].run.tool_calls[0].result == "contents of x"
    sync = agent(StreamScript(say("sync client, async run")))

    async def go_sync() -> list[Any]:
        return [e async for e in sync.arun("go", stream=True, stream_tokens=True)]

    assert asyncio.run(go_sync())[-1].run.content == "sync client, async run"


def test_continue_run_can_stream_tokens() -> None:
    gate = Gate([require_approval(["read_file"])], mode="enforce")
    a = agent(StreamScript(call("read_file", {"path": "a"}), say("after approval")),
              tools=[read_file], gate=gate)  # fmt: skip
    run = a.run("go")
    assert run.status == "paused"
    evs = list(a.continue_run(run, stream=True, stream_tokens=True))
    assert "".join(e.data["delta"] for e in evs if e.event is RunEvent.run_content) == (
        "after approval"
    )
    with pytest.raises(ValueError):
        a.continue_run(run, stream_tokens=True)


def test_debug_does_not_print_each_delta(capsys: pytest.CaptureFixture[str]) -> None:
    events(agent(StreamScript(say("a fairly long answer that streams")), debug=True))
    assert "RunContent" not in capsys.readouterr().err


def test_openai_assembler_merges_reasoning_and_tool_calls_by_id() -> None:
    asm = OpenAIAssembler()
    asm.add(
        {"choices": [{"delta": {"reasoning_details": [{"index": 0, "type": "t", "text": "a"}]}}]}
    )
    asm.add({"choices": [{"delta": {"reasoning_details": [{"index": 0, "text": "b"}]}}]})
    asm.add({"choices": [{"delta": {"reasoning": "think"}}]})
    asm.add({"choices": [{"delta": {"refusal": "no"}}]})
    tc = {"id": "x1", "function": {"name": "f", "arguments": {"k": 1}}}
    asm.add({"choices": [{"delta": {"tool_calls": [tc]}}]})
    msg = asm.reply()["choices"][0]["message"]
    assert msg["reasoning_details"] == [{"index": 0, "type": "t", "text": "ab"}]
    assert msg["reasoning"] == "think" and msg["refusal"] == "no"
    assert msg["tool_calls"][0]["function"] == {"name": "f", "arguments": '{"k": 1}'}


def test_anthropic_stream_through_the_agent() -> None:
    def events_for(blocks: list[Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 10}}}
        ]
        for i, (start, deltas) in enumerate(blocks):
            out.append({"type": "content_block_start", "index": i, "content_block": start})
            out += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
            out.append({"type": "content_block_stop", "index": i})
        out += [
            {"type": "ping"},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 5},
            },
            {"type": "message_stop"},
        ]
        return out

    first = events_for([
        ({"type": "thinking", "thinking": ""}, [{"type": "thinking_delta", "thinking": "hm"},
                                                {"type": "signature_delta", "signature": "s"}]),
        ({"type": "tool_use", "id": "t1", "name": "read_file", "input": {}},
         [{"type": "input_json_delta", "partial_json": '{"pa'},
          {"type": "input_json_delta", "partial_json": 'th": "a"}'}]),
    ])  # fmt: skip
    words = [{"type": "text_delta", "text": "Read "}, {"type": "text_delta", "text": "it."}]
    second = events_for([({"type": "text", "text": ""}, words)])
    replies = [iter(first), iter(second)]
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: replies.pop(0)))
    a = Agent(Model("c", client, "anthropic"), tools=[read_file], gate=Gate())
    evs = events(a)
    run = evs[-1].run
    assert run.content == "Read it." and run.tool_calls[0].args == {"path": "a"}
    assert run.tokens == 30
    thinking = run.messages[1]["content"][0]
    assert thinking == {"type": "thinking", "thinking": "hm", "signature": "s"}
    empty = AnthropicAssembler()
    use = {"type": "tool_use", "id": "t", "name": "f", "input": {}}
    empty.add({"type": "content_block_start", "index": 0, "content_block": use})
    empty.add({"type": "content_block_stop", "index": 0})
    assert empty.reply()["content"][0]["input"] == {}


class Lines:
    """A fake HTTP response for EventStream."""

    def __init__(self, *lines: str) -> None:
        self.lines = [line.encode() + b"\n" for line in lines]
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        return iter(self.lines)

    def close(self) -> None:
        self.closed = True


def test_event_stream_parses_server_sent_events() -> None:
    resp = Lines(": keep-alive", "event: delta", 'data: {"a": 1}', "", "data: {", 'data: "b": 2}',
                 "", "data: [DONE]", "", 'data: {"never": 1}', "")  # fmt: skip
    stream = EventStream(resp, "https://x")
    assert list(stream) == [{"a": 1}, {"b": 2}] and resp.closed
    with pytest.raises(ProviderError, match="overloaded") as info:
        list(EventStream(Lines('data: {"type": "error", "error": {"message": "overloaded"}}',
                               ""), "https://x"))  # fmt: skip
    assert info.value.status is None
    with pytest.raises(ProviderError) as coded:
        list(EventStream(Lines('data: {"error": {"message": "busy", "code": 503}}', ""), "u"))
    assert coded.value.status == 503
    with pytest.raises(ProviderError, match="not JSON"):
        list(EventStream(Lines("data: nope", ""), "u"))
    with EventStream(Lines('data: {"a": 1}'), "u") as tail:
        assert next(tail) == {"a": 1}  # a last event with no blank line after it


def test_stdlib_client_streams_over_http(server: str) -> None:
    from aeon.agents import OpenAICompatible
    from tests.conftest import _Handler

    sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks(say("streamed over http")))
    _Handler.replies = [(200, (sse + "data: [DONE]\n\n").encode()), (503, b'{"error": "busy"}')]
    client = OpenAICompatible(server + "/v1", api_key="k")
    evs = events(Agent(Model("m", client, "openai", "openai"), gate=Gate()))
    assert evs[-1].run.content == "streamed over http" and evs[-1].run.tokens == 7
    seen = _Handler.seen[0]
    assert seen["body"]["stream"] is True and seen["headers"]["accept"] == "text/event-stream"
    with pytest.raises(ProviderError) as info:  # an HTTP error is raised by create itself
        client.chat.completions.create(model="m", messages=[], stream=True)
    assert info.value.status == 503


def test_a_stream_cut_inside_a_tool_call_never_runs_the_tool() -> None:
    ran: list[str] = []

    def rm(path: str) -> str:
        """Remove a file."""
        ran.append(path)
        return "removed"

    cut = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "tool_use", "id": "t", "name": "rm", "input": {}}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "input_json_delta", "partial_json": '{"path": "/e'}},
    ]  # fmt: skip
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: iter(cut)))
    with pytest.raises(ProviderError, match="before message_stop"):
        events(Agent(Model("c", client, "anthropic"), tools=[rm], gate=Gate()))
    head = {"index": 0, "id": "c1", "function": {"name": "rm", "arguments": ""}}
    openai_cut = Closable([{"choices": [{"delta": {"tool_calls": [head]}}]}])
    with pytest.raises(ProviderError, match="inside a tool call"):
        events(agent(chat(lambda **kw: openai_cut), tools=[rm]))
    assert ran == [] and openai_cut.closed
    text_only = [{"choices": [{"delta": {"content": "no finish reason"}}]}]
    run = events(agent(chat(lambda **kw: iter(text_only))))[-1].run
    assert run.content == "no finish reason"


def chat(create: Any) -> Any:
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def test_an_error_inside_a_chunk_with_choices_is_raised() -> None:
    line = 'data: {"error": {"message": "upstream died"}, "choices": [{"finish_reason": "error"}]}'
    with pytest.raises(ProviderError, match="upstream died"):
        list(EventStream(Lines(line, ""), "u"))
    asm = OpenAIAssembler()
    asm.add({"choices": [{"delta": {"content": "half"}, "finish_reason": "error"}]})
    with pytest.raises(Exception, match="with an error"):
        asm.check()


def test_a_dropped_connection_mid_stream_is_a_provider_error() -> None:
    import http.client

    class Dropping(Lines):
        def __iter__(self) -> Iterator[bytes]:
            yield b'data: {"a": 1}\n'
            yield b"\n"
            raise http.client.IncompleteRead(b"")

    with pytest.raises(ProviderError, match="broke"):
        list(EventStream(Dropping(), "u"))


def test_parallel_tool_calls_sent_with_one_index_stay_apart() -> None:
    asm = OpenAIAssembler()
    for tc in [
        {"index": 0, "id": "a", "function": {"name": "f", "arguments": '{"x": 1}'}},
        {"index": 0, "id": "b", "function": {"name": "g", "arguments": '{"y": '}},
        {"index": 0, "function": {"arguments": "2}"}},
    ]:
        asm.add({"choices": [{"delta": {"tool_calls": [tc]}}]})
    asm.add({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    asm.check()
    calls = asm.reply()["choices"][0]["message"]["tool_calls"]
    assert [(c["id"], c["function"]["name"], c["function"]["arguments"]) for c in calls] == [
        ("a", "f", '{"x": 1}'),
        ("b", "g", '{"y": 2}'),
    ]


def test_a_halted_stream_counts_its_tokens_and_keeps_the_text_so_far() -> None:
    gate = Gate(mode="enforce")

    def engage(served: int) -> None:
        if served == 3:
            gate.engage_kill_switch("operator")

    client = StreamScript(say("abcdefghi"), before=engage)
    evs = events(agent(client, gate=gate))
    run = evs[-1].run
    deltas = "".join(e.data["delta"] for e in evs if e.event is RunEvent.run_content)
    assert run.stop_reason == "kill_switch" and run.content in ("", None)
    assert deltas and "abcdefghi".startswith(deltas)  # sent before the halt, not lost
    assert run.estimated_tokens > 0 and run.tokens == run.estimated_tokens


def test_an_async_stream_is_closed_on_halt_and_when_abandoned() -> None:
    gate = Gate(mode="enforce")
    streams: list[Any] = []

    class AStream:
        def __init__(self, items: list[Any], engage_at: int | None) -> None:
            self.items, self.n, self.engage_at, self.closed = iter(items), 0, engage_at, False

        def __aiter__(self) -> AStream:
            return self

        async def __anext__(self) -> Any:
            self.n += 1
            if self.n == self.engage_at:
                gate.engage_kill_switch("operator")
            try:
                return next(self.items)
            except StopIteration:
                raise StopAsyncIteration from None

        async def close(self) -> None:
            self.closed = True

    class Client(Script):
        def __init__(self, engage_at: int | None) -> None:
            super().__init__(say("a long answer that keeps going and going"))
            self.engage_at = engage_at

        async def create(self, **kw: Any) -> Any:  # type: ignore[override]
            stream = AStream(chunks(super().create(**kw)), self.engage_at)
            streams.append(stream)
            return stream

    async def halted() -> Any:
        return [e async for e in agent(Client(3), gate=gate).arun(
            "go", stream=True, stream_tokens=True)][-1].run  # fmt: skip

    assert asyncio.run(halted()).stop_reason == "kill_switch" and streams[-1].closed
    gate.reset_kill_switch() if hasattr(gate, "reset_kill_switch") else None

    async def abandoned() -> None:
        events = agent(Client(None), gate=Gate()).arun("go", stream=True, stream_tokens=True)
        async for ev in events:
            if ev.event is RunEvent.run_content:
                break
        await events.aclose()
        await asyncio.sleep(0)

    asyncio.run(abandoned())
    assert streams[-1].closed


def test_a_sync_run_with_an_async_streaming_client_leaves_nothing_unawaited() -> None:
    import warnings

    class AsyncClient(Script):
        async def create(self, **kw: Any) -> Any:  # type: ignore[override]
            return iter(chunks(super().create(**kw)))

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(RuntimeError, match="arun"):
            events(agent(AsyncClient(say("x"))))


def test_an_empty_stream_falls_back() -> None:
    class Empty(Script):
        def __init__(self) -> None:
            super().__init__()
            self.stream = Closable([])

        def create(self, **kw: Any) -> Any:
            return self.stream

    empty = Empty()
    second = StreamScript(say("from b"))
    a = Agent(Model("a", empty, "openai"), fallback_models=[Model("b", second, "openai")],
              gate=Gate())  # fmt: skip
    evs = events(a)
    assert evs[-1].run.content == "from b" and evs[-1].run.model == "b"
    assert "before the first chunk" in evs[-1].run.fallbacks[0]["error"]
    assert empty.stream.closed
    alone = Agent(Model("a", Empty(), "openai"), gate=Gate())
    with pytest.raises(ProviderError, match="before the first chunk"):
        events(alone)


def test_an_empty_async_stream_falls_back() -> None:
    closed: list[bool] = []

    class EmptyAsyncStream:
        def __aiter__(self) -> Any:
            return self

        async def __anext__(self) -> Any:
            raise StopAsyncIteration

        async def aclose(self) -> None:
            closed.append(True)

    class EmptyAsync(Script):
        async def create(self, **kw: Any) -> Any:  # type: ignore[override]
            return EmptyAsyncStream()

    second = StreamScript(say("from b"))
    a = Agent(Model("a", EmptyAsync(), "openai"), fallback_models=[Model("b", second, "openai")],
              gate=Gate())  # fmt: skip

    async def go() -> list[Any]:
        return [e async for e in a.arun("go", stream=True, stream_tokens=True)]

    evs = asyncio.run(go())
    assert evs[-1].run.content == "from b" and evs[-1].run.model == "b"
    assert closed == [True]


def test_an_empty_stream_after_the_kill_switch_stops_the_run_cleanly() -> None:
    gate = Gate(mode="enforce")

    class EmptyAfterStop(Script):
        def create(self, **kw: Any) -> Any:
            gate.engage_kill_switch("operator")  # engaged while the request is in flight
            return Closable([])

    second = StreamScript(say("never asked"))
    a = Agent(Model("a", EmptyAfterStop(), "openai"),
              fallback_models=[Model("b", second, "openai")], gate=gate)  # fmt: skip
    run = events(a)[-1].run
    assert run.stop_reason == "kill_switch" and run.fallbacks == []
    assert second.requests == []


def test_all_zero_usage_is_estimated() -> None:
    class ZeroUsage(StreamScript):
        def create(self, **kw: Any) -> Any:
            stream = super().create(**kw)
            stream.items = iter([*list(stream.items)[:-1], {"choices": [], "usage": {
                "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}])  # fmt: skip
            return stream

    run = events(agent(ZeroUsage(say("hello there"))))[-1].run
    assert run.estimated_tokens > 0 and run.tokens == run.estimated_tokens
