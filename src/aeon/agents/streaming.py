"""Assemble a streamed model reply into the shape of a non-streamed one.

The agent loop sends a request with ``stream=True``, hands each chunk to one of the
assemblers below as it arrives (and passes the text on as ``RunContent`` events), and
then parses ``reply()`` exactly as it parses a normal reply. Tools only run after the
whole reply is assembled, so the gate never sees a partial argument.

Chunks may be plain dicts (the built-in clients) or SDK objects (``openai``,
``anthropic``); both are read through :func:`aeon.adapters._common.get`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from aeon.adapters._common import get

__all__ = [
    "END",
    "AnthropicAssembler",
    "IncompleteStream",
    "OpenAIAssembler",
    "estimate_tokens",
    "plain",
]

END: Any = object()  # what a pull returns at the end of a stream


class IncompleteStream(Exception):
    """A stream ended, or reported an error, before the reply was complete."""


def plain(obj: Any) -> Any:
    """A JSON-like copy of an SDK object (or the object itself when already plain)."""
    if isinstance(obj, Mapping):
        return {k: plain(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [plain(v) for v in obj]
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        return dump(exclude_none=True)
    return obj


class OpenAIAssembler:
    """Chat Completions chunks to one ``{"choices": [{"message": ...}], "usage": ...}``."""

    def __init__(self) -> None:
        self.text: list[str] = []
        self.reasoning: list[str] = []
        self.details: list[dict[str, Any]] = []
        self.tools: dict[Any, dict[str, Any]] = {}
        self.slot_for: dict[int, Any] = {}  # tool call position to its current slot
        self.refusal: list[str] = []
        self.usage: Any = None
        self.finish_reason: Any = None
        self.whole: Any = None  # a server that ignored stream=True sent a normal reply

    def add(self, chunk: Any) -> str:
        """Take one chunk; return the text it adds."""
        if get(chunk, "object") == "chat.completion" or (
            get(chunk, "choices") and get(get(chunk, "choices")[0], "message") is not None
        ):
            self.whole = chunk
            return str(get(get(get(chunk, "choices")[0], "message"), "content") or "")
        usage = get(chunk, "usage")
        if usage:
            self.usage = usage
        choices = get(chunk, "choices") or []
        if not choices:  # the usage chunk at the end, content-filter notes
            return ""
        choice = choices[0]
        self.finish_reason = get(choice, "finish_reason") or self.finish_reason
        delta = get(choice, "delta") or {}
        if get(delta, "refusal"):
            self.refusal.append(str(get(delta, "refusal")))
        if get(delta, "reasoning"):
            self.reasoning.append(str(get(delta, "reasoning")))
        for item in get(delta, "reasoning_details") or []:
            self._detail(plain(item))
        for position, tc in enumerate(get(delta, "tool_calls") or []):
            self._tool(tc, position)
        text = get(delta, "content")
        if text:
            self.text.append(str(text))
            return str(text)
        return ""

    def _detail(self, item: dict[str, Any]) -> None:
        index = item.get("index")
        for known in self.details:
            if index is not None and known.get("index") == index:
                for key, value in item.items():
                    if key in ("text", "summary", "data") and isinstance(value, str):
                        known[key] = known.get(key, "") + value
                    elif value is not None:
                        known[key] = value
                return
        self.details.append(dict(item))

    def _tool(self, tc: Any, position: int) -> None:
        index = get(tc, "index")
        base = int(index) if index is not None else position
        key = self.slot_for.get(base, base)
        call_id = get(tc, "id")
        known = self.tools.get(key)
        if call_id and known is not None and known["id"] not in (None, call_id):
            key = (base, call_id)  # a server that sends one index for parallel calls
        self.slot_for[base] = key
        slot = self.tools.setdefault(
            key, {"id": None, "type": "function", "function": {"name": "", "arguments": ""}}
        )
        if get(tc, "id"):
            slot["id"] = get(tc, "id")
        fn = get(tc, "function") or {}
        if get(fn, "name") and not slot["function"]["name"]:
            slot["function"]["name"] = str(get(fn, "name"))
        args = get(fn, "arguments")
        if args:
            slot["function"]["arguments"] += args if isinstance(args, str) else json.dumps(args)

    def check(self) -> None:
        """Raise :class:`IncompleteStream` unless the reply is complete.

        A reply with tool calls must end with a ``finish_reason``, so a cut stream never
        hands half-sent arguments to the gate. A plain text reply is accepted without one,
        since some compatible servers omit it.
        """
        if self.whole is not None:
            return
        if self.finish_reason == "error":
            raise IncompleteStream("the server ended the stream with an error")
        if self.tools and self.finish_reason is None:
            raise IncompleteStream("the stream ended inside a tool call")

    def reply(self) -> Any:
        """The assembled reply, shaped like a non-streamed Chat Completions reply."""
        if self.whole is not None:
            return self.whole
        message: dict[str, Any] = {"role": "assistant", "content": "".join(self.text) or None}
        if self.tools:
            message["tool_calls"] = list(self.tools.values())
        if self.reasoning:
            message["reasoning"] = "".join(self.reasoning)
        if self.details:
            message["reasoning_details"] = self.details
        if self.refusal:
            message["refusal"] = "".join(self.refusal)
        choice = {"message": message, "finish_reason": self.finish_reason}
        return {"choices": [choice], "usage": plain(self.usage)}


class AnthropicAssembler:
    """Messages API stream events to one ``{"content": [...], "usage": ...}``."""

    def __init__(self) -> None:
        self.blocks: dict[int, dict[str, Any]] = {}
        self.json: dict[int, list[str]] = {}
        self.usage: dict[str, Any] = {}
        self.stop_reason: Any = None
        self.stopped = False  # message_stop arrived
        self.whole: Any = None

    def add(self, event: Any) -> str:
        """Take one event; return the text it adds."""
        kind = get(event, "type")
        if kind == "message" and get(event, "content") is not None:  # not streamed after all
            self.whole = event
            return "".join(
                str(get(b, "text", "")) for b in get(event, "content") if get(b, "type") == "text"
            )
        if kind == "message_start":
            self._usage(get(get(event, "message"), "usage"))
        elif kind == "content_block_start":
            index = int(get(event, "index", 0))
            block = plain(get(event, "content_block")) or {}
            if block.get("type") == "tool_use":
                block["input"] = {}
                self.json[index] = []
            self.blocks[index] = block
        elif kind == "content_block_delta":
            return self._delta(int(get(event, "index", 0)), get(event, "delta"))
        elif kind == "content_block_stop":
            self._stop_block(int(get(event, "index", 0)))
        elif kind == "message_stop":
            self.stopped = True
        elif kind == "message_delta":
            self.stop_reason = get(get(event, "delta"), "stop_reason") or self.stop_reason
            self._usage(get(event, "usage"))
        return ""

    def _stop_block(self, index: int) -> None:
        if index not in self.json:
            return
        raw = "".join(self.json.pop(index))
        block = self.blocks.get(index, {})
        try:
            block["input"] = json.loads(raw) if raw.strip() else {}
        except (ValueError, RecursionError):
            block["input"] = raw  # the loop reports bad arguments to the model

    def _delta(self, index: int, delta: Any) -> str:
        block = self.blocks.setdefault(index, {"type": "text", "text": ""})
        kind = get(delta, "type")
        if kind == "text_delta":
            text = str(get(delta, "text", ""))
            block["text"] = block.get("text", "") + text
            return text
        if kind == "input_json_delta":
            self.json.setdefault(index, []).append(str(get(delta, "partial_json", "")))
        elif kind == "thinking_delta":
            block["thinking"] = block.get("thinking", "") + str(get(delta, "thinking", ""))
        elif kind == "signature_delta":
            block["signature"] = str(get(delta, "signature", ""))
        return ""

    def _usage(self, usage: Any) -> None:
        for key in ("input_tokens", "output_tokens"):
            value = get(usage, key) if usage is not None else None
            if isinstance(value, int):
                self.usage[key] = value

    def check(self) -> None:
        """Raise :class:`IncompleteStream` unless ``message_stop`` arrived."""
        if self.whole is None and (not self.stopped or self.json):
            raise IncompleteStream("the stream ended before message_stop")

    def reply(self) -> Any:
        """The assembled reply, shaped like a non-streamed Messages API reply."""
        if self.whole is not None:
            return self.whole
        content = [self.blocks[i] for i in sorted(self.blocks)]
        return {"content": content, "usage": dict(self.usage), "stop_reason": self.stop_reason}


def estimate_tokens(messages: Any, reply_text: str) -> int:
    """About four characters per token, for a stream that sent no usage."""
    sent = len(json.dumps(messages, default=str))
    return max(1, (sent + len(reply_text)) // 4)
