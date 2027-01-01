"""The agent: a model, gated tools, instructions, and the loop between them.

:class:`Agent` sends the conversation to the model, runs each tool call through a
:class:`~aeon.adapters.ToolBox` (so through the gate), returns the results, and repeats
until the model answers without a tool call. Around that loop it adds what an agent
application needs: sessions and user memory in SQLite, structured output, step events,
and human approval for tools behind a ``require_approval`` rule.

Nothing here imports a provider SDK. The loop stops before the next model call when the
operator kill-switch is engaged or the agent is held in Safe State.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Generator, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from functools import partial
from typing import Any, Literal

from aeon._util import pretty_json, show_answer, show_call, show_text
from aeon.adapters._common import (
    as_text,
    blocked_message,
    get,
    parse_arguments,
    takes_session_state,
    text_of,
    total_tokens,
)
from aeon.adapters.anthropic import tool_specs as anthropic_specs
from aeon.adapters.openai import tool_specs as openai_specs
from aeon.adapters.plain import ToolBox
from aeon.agents.clients import ProviderError
from aeon.agents.guardrails import Guardrail, Rejection, check, name_of, user_texts
from aeon.agents.models import Model, resolve_model
from aeon.agents.schema import OutputSchema, unescaped
from aeon.agents.storage import SqliteDb
from aeon.agents.streaming import (
    END,
    AnthropicAssembler,
    IncompleteStream,
    OpenAIAssembler,
    estimate_tokens,
    plain,
)
from aeon.axioms import ActionBlocked, ActionLimited, Gate, default_gate
from aeon.provenance import Ledger, _prompt_is_the_users, tracking

logger = logging.getLogger(__name__)

__all__ = ["Agent", "AgentRun", "Event", "RunEvent", "RunOutput", "ToolCall", "is_transient"]

_TRANSIENT_STATUS = frozenset({404, 408, 409, 425, 429})
_TRANSIENT_NAMES = frozenset(
    {"APIConnectionError", "APITimeoutError", "InternalServerError", "RateLimitError",
     "ServiceUnavailableError", "OverloadedError"}
)  # fmt: skip
_OPENAI_FIELDS = frozenset({"role", "content", "tool_calls", "tool_call_id", "name"})
_PROVIDER_BLOCKS = frozenset({"thinking", "redacted_thinking"})


def is_transient(exc: BaseException) -> bool:
    """Whether a model request error is worth sending to the next model.

    True for no usable response (unreachable, timeout, a reply that is not JSON), HTTP
    404 (model gone or no endpoint for the request), 408, 409, 425, 429 and 5xx, and for
    the official SDKs' connection, timeout, rate limit and server errors. False for
    anything else: bad requests, auth errors and bugs in the caller would fail the same
    way on every model.
    """
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if type(exc).__name__ in _TRANSIENT_NAMES:
        return True
    status = getattr(exc, "status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    if isinstance(exc, ProviderError) and status is None:
        return True  # no response, or a reply that was not a JSON object
    return isinstance(status, int) and (status in _TRANSIENT_STATUS or status >= 500)


Status = Literal["completed", "paused", "stopped"]
StopReason = Literal[
    "done",
    "max_steps",
    "kill_switch",
    "safe_state",
    "paused",
    "bad_output",
    "input_rejected",
    "output_rejected",
]
Hook = Callable[["RunOutput"], Any]
WITHHELD = "[answer withheld by an output guardrail]"
WITHHELD_INPUT = "[input withheld by an input guardrail]"

# the agent and the user of the run whose tool is running; set around each tool call
_memory_of: ContextVar[tuple[Agent, str | None] | None] = ContextVar(
    "aeon_agent_memory_of", default=None
)


@dataclass(frozen=True)
class _Call:
    """Effect: call ``fn`` (a model request, a hook, an approval function).

    Under arun() ``fn`` runs in a worker thread, so a sync client or hook does not block
    the event loop; an awaitable it returns (an async client, an async hook) is awaited.
    """

    fn: Callable[[], Any]
    request: bool = False  # a model request: an async client needs arun()


@dataclass(frozen=True)
class _ToolExec:
    """Effect: run a tool through the gate; ``approved`` when a human said yes."""

    name: str
    args: Mapping[str, Any]
    approved: bool = False
    user: str | None = None
    state: dict[str, Any] | None = None  # the run's session state, for tools that take it
    ledger: Ledger | None = None  # the run's provenance ledger, when it tracks one


_Effect = _Call | _ToolExec
_Steps = Generator[Any, Any, None]
Approval = Literal["pause", "deny"] | Callable[["ToolCall"], bool]


def _tracking(ledger: Ledger | None) -> AbstractContextManager[Any]:
    """Track provenance in ``ledger`` while a tool runs; nothing when the run has none."""
    return tracking(ledger) if ledger is not None else nullcontext()


class RunEvent(str, Enum):
    """The steps of a run, in the order they happen."""

    run_started = "RunStarted"
    run_content = "RunContent"
    model_request_started = "ModelRequestStarted"
    model_request_completed = "ModelRequestCompleted"
    model_fallback = "ModelFallback"
    tool_call_started = "ToolCallStarted"
    tool_call_completed = "ToolCallCompleted"
    tool_call_blocked = "ToolCallBlocked"
    tool_call_approval_required = "ToolCallApprovalRequired"
    guardrail_tripped = "GuardrailTripped"
    run_paused = "RunPaused"
    run_completed = "RunCompleted"
    run_stopped = "RunStopped"


@dataclass
class ToolCall:
    """One tool call the model asked for, and what happened to it.

    Attributes:
        name: Tool name as the model sent it.
        args: Decoded arguments (empty when they could not be decoded).
        result: The text returned to the model (empty while approval is pending).
        is_error: The call failed, was blocked, denied, or had bad arguments.
        blocked: The gate (or the human) denied the call.
        approval_required: A LIMIT rule asked for human approval.
        approved: The human's answer, once given.
        call_id: The provider's id for the call.
    """

    name: str
    args: dict[str, Any]
    result: str = ""
    is_error: bool = False
    blocked: bool = False
    approval_required: bool = False
    approved: bool | None = None
    call_id: str | None = None


@dataclass
class RunOutput:
    """The outcome of one run.

    Attributes:
        content: The answer: text, or the parsed object when ``output_schema`` is set.
        text: The model's final text, unparsed.
        status: ``completed``, ``paused`` (waiting for approval) or ``stopped``.
        stop_reason: Why the loop ended.
        pending: Tool calls waiting for approval when the run is paused.
        model: The model that answered the last request (a fallback, if one was used).
        fallbacks: One entry per failed request that moved to the next model
            (``model``, ``next``, ``error``, ``step``).
        rejection: The guardrail rejection that stopped the run, if one did.
        hook_errors: ``"hook: Error: message"`` for each post-run hook that raised.
        estimated_tokens: Tokens counted by estimate (about four characters per token)
            because a streamed reply came without usage; included in ``tokens``.
        session_state: The run's session state, as the tools left it.
        session_state_conflict: True when another run saved the session's state while
            this one ran, so this run's state was not saved.
        provenance: The run's :class:`~aeon.provenance.Ledger` when the agent tracks
            provenance: the untrusted content that entered the run (digests, no text).
    """

    run_id: str
    agent: str
    model: str
    session_id: str | None = None
    user_id: str | None = None
    content: Any = None
    text: str | None = None
    status: Status = "stopped"
    stop_reason: StopReason = "max_steps"
    steps: int = 0
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens: int = 0
    duration_s: float = 0.0
    messages: list[Any] = field(default_factory=list)
    pending: list[ToolCall] = field(default_factory=list)
    input: str = ""
    system: str | None = field(default=None, repr=False)
    batch: list[ToolCall] = field(default_factory=list, repr=False)
    schema_retries: int = field(default=0, repr=False)
    fallbacks: list[dict[str, Any]] = field(default_factory=list)
    estimated_tokens: int = 0
    session_state: dict[str, Any] = field(default_factory=dict)
    session_state_conflict: bool = False
    stream_tokens: bool = field(default=False, repr=False)
    state_version: int | None = field(default=None, repr=False)  # loaded from the db
    state_stored: str | None = field(default=None, repr=False)  # digest of what was loaded
    model_index: int = field(default=0, repr=False)
    rejection: Rejection | None = None
    hook_errors: list[str] = field(default_factory=list)
    provenance: Ledger | None = field(default=None, repr=False)

    @property
    def blocked(self) -> list[ToolCall]:
        """The calls the gate or the human denied."""
        return [c for c in self.tool_calls if c.blocked]


AgentRun = RunOutput  # earlier name


@dataclass(frozen=True)
class Event:
    """One step of a run. ``run`` is set on the terminal and paused events."""

    event: RunEvent
    run_id: str
    data: Mapping[str, Any] = field(default_factory=dict)
    run: RunOutput | None = None


class Agent:
    """A model with tools behind the gate.

    Args:
        model: ``"provider:model"`` (``openrouter``, ``openai``, ``anthropic``, ``groq``,
            ``ollama``), a model id together with ``client=``, or a :class:`Model`.
        tools: Plain functions (their signature and docstring become the tool spec), or
            a :class:`~aeon.adapters.ToolBox`.
        name: The agent's name in the gate, the audit log and the session store.
        role: One line on what the agent does, used when it is a team member.
        instructions: System instructions, a string or a list of strings.
        gate: The gate for the tools. Defaults to the process default gate.
        client: An SDK or HTTP client, instead of building one from ``model``.
        db: A :class:`SqliteDb` for sessions and memory.
        session_id: Default session for :meth:`run`.
        user_id: Default user for :meth:`run`.
        add_history_to_context: Prepend earlier turns of the session.
        num_history_runs: How many earlier turns.
        enable_agentic_memory: Give the model an ``update_user_memory`` tool (gated like
            any tool) and put the saved facts in context. Needs ``db`` and a user id.
        add_datetime_to_context: Put the current UTC time in the instructions.
        session_state: Default state of a session, a JSON-serializable dict. A tool that
            names a ``session_state`` parameter gets the run's state there (the model
            never sees or sets it). With ``db`` and a session id the state is saved
            when the run ends and loaded by the next run of that session.
        add_session_state_to_context: Put the state, as JSON data, in the instructions.
        output_schema: A dataclass, Pydantic model or JSON schema dict for the answer.
        approval: For a tool behind ``require_approval``: ``"pause"`` (the run pauses,
            :meth:`continue_run` resumes it), ``"deny"``, or a function that decides.
        fallback_models: Models to try, in order, when a request fails with a transient
            error (unreachable server, timeout, HTTP 404, 408, 429 or 5xx). The run stays
            on the model that answered. They must speak the same API as ``model`` (Chat
            Completions or Messages). ``run.model`` names the model that answered last.
        fallback_on: Decides which errors move to the next model. Defaults to
            :func:`is_transient`.
        input_guardrails: Functions ``(text) -> reason | None`` run on every user message
            of the turn before the first model call. A reason (or an error) stops the run
            with ``stop_reason="input_rejected"``. See :mod:`aeon.agents.guardrails`.
        output_guardrails: The same, on the final answer before it is accepted
            (``"output_rejected"``); the answer is withheld from the run and the session.
        pre_hooks: Functions ``(run) -> None`` called once at the start of a run, before
            the input guardrails. They may change ``run.messages``. An error propagates
            and ends the run there: nothing is stored and no post-run hook is called.
        post_hooks: Functions ``(run) -> None`` called once when a run ends (completed or
            stopped, not paused), after it is stored. An error is recorded in
            ``run.hook_errors`` and the audit log, and the remaining hooks still run.
        max_steps: Maximum model calls per run.
        max_tokens: Output cap per model call (Messages API default: 1024).
        request: Extra fields for every model request, for example ``{"temperature": 0}``.
        debug: Print every step to stderr. Also on with ``AEON_DEBUG_AGENT=1``.
        provenance: Track untrusted content: ``True`` opens a new
            :class:`~aeon.provenance.Ledger` for each run, a ``Ledger`` is shared by every
            run. Tool calls are decided with it in context, so
            :func:`~aeon.axioms.builtin.provenance_guard` can flag them, and the results
            of an untrusted MCP server (:class:`aeon.mcp.GatedMcp`) are recorded in it.
            The instructions and the user messages of the run are recorded as trusted
            text, so a value the user typed does not count as one that came from that
            content. A prompt a model wrote (a delegated task, a later workflow step) is not.

    Example:
        >>> agent = Agent("openrouter:openai/gpt-4o-mini", tools=[read_file])  # doctest: +SKIP
        >>> agent.print_response("Summarise notes.txt")  # doctest: +SKIP
    """

    def __init__(
        self,
        model: str | Model,
        tools: Sequence[Callable[..., Any]] | ToolBox = (),
        *,
        name: str = "agent",
        role: str | None = None,
        instructions: str | Sequence[str] | None = None,
        gate: Gate | None = None,
        client: Any = None,
        db: SqliteDb | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        add_history_to_context: bool = False,
        num_history_runs: int = 3,
        enable_agentic_memory: bool = False,
        add_datetime_to_context: bool = False,
        session_state: Mapping[str, Any] | None = None,
        add_session_state_to_context: bool = False,
        output_schema: Any = None,
        approval: Approval = "pause",
        fallback_models: Sequence[str | Model] = (),
        fallback_on: Callable[[BaseException], bool] | None = None,
        input_guardrails: Sequence[Guardrail] = (),
        output_guardrails: Sequence[Guardrail] = (),
        pre_hooks: Sequence[Hook] = (),
        post_hooks: Sequence[Hook] = (),
        max_steps: int = 10,
        max_tokens: int | None = None,
        request: Mapping[str, Any] | None = None,
        debug: bool = False,
        provenance: bool | Ledger = False,
    ) -> None:
        if max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        if enable_agentic_memory and db is None:
            raise ValueError("enable_agentic_memory needs db=SqliteDb(...)")
        self.model = resolve_model(model, client)
        self.fallback_models = [resolve_model(m) for m in fallback_models]
        self.fallback_on = fallback_on or is_transient
        self.input_guardrails = list(input_guardrails)
        self.output_guardrails = list(output_guardrails)
        self.pre_hooks = list(pre_hooks)
        self.post_hooks = list(post_hooks)
        for fb in self.fallback_models:
            if fb.wire != self.model.wire:
                raise ValueError(
                    f"fallback model {fb.id!r} speaks the {fb.wire} API and {self.model.id!r} "
                    f"the {self.model.wire} API; fallbacks must share the primary's API"
                )
        self.name = name
        self.role = role
        self.toolbox = _toolbox(tools, gate, name)
        self.instructions = (
            [instructions] if isinstance(instructions, str) else list(instructions or [])
        )
        self.db = db
        self.session_id = session_id
        self.user_id = user_id
        self.session_state = _json_copy(session_state or {}, "session_state")
        self.add_session_state_to_context = add_session_state_to_context
        self.add_history_to_context = add_history_to_context
        self.num_history_runs = num_history_runs
        self.enable_agentic_memory = enable_agentic_memory
        self.add_datetime_to_context = add_datetime_to_context
        self.schema = OutputSchema.of(output_schema) if output_schema is not None else None
        self.approval = approval
        self.max_steps = max_steps
        self.max_tokens = max_tokens
        self.request = dict(request or {})
        self.debug = debug or os.environ.get("AEON_DEBUG_AGENT", "") not in ("", "0")
        self.provenance = provenance
        if enable_agentic_memory:
            yours = self.toolbox.tools.get("update_user_memory")
            # agents that share a ToolBox each register this method: that is not a clash
            if yours is not None and not isinstance(getattr(yours, "__self__", None), Agent):
                logger.warning(
                    "agent %r: enable_agentic_memory replaced your tool update_user_memory", name
                )
            self.toolbox.add("update_user_memory", self._update_user_memory)

    def __repr__(self) -> str:
        return f"Agent({self.name!r}, model={self.model.id!r}, tools={list(self.toolbox.tools)})"

    @property
    def gate(self) -> Gate:
        """The gate every tool call goes through."""
        return self.toolbox.gate if self.toolbox.gate is not None else default_gate()

    # -- public API --------------------------------------------------------------------

    def run(
        self,
        input: str | Sequence[Any],  # noqa: A002 - the conventional name for run input
        *,
        stream: bool = False,
        session_id: str | None = None,
        user_id: str | None = None,
        session_state: Mapping[str, Any] | None = None,
        stream_tokens: bool = False,
    ) -> Any:
        """Run the loop for one input.

        Returns a :class:`RunOutput`, or with ``stream=True`` an iterator of
        :class:`Event` whose last item carries the run in ``event.run``.
        """
        _tokens_need_stream(stream, stream_tokens)
        steps = self._start(input, session_id, user_id, session_state, stream_tokens)
        events = self._drive(steps)
        return events if stream else _drain(events)

    def arun(
        self,
        input: str | Sequence[Any],  # noqa: A002
        *,
        stream: bool = False,
        session_id: str | None = None,
        user_id: str | None = None,
        session_state: Mapping[str, Any] | None = None,
        stream_tokens: bool = False,
    ) -> Any:
        """Async :meth:`run`: ``await agent.arun(...)``, or ``async for`` with ``stream=True``.

        Async clients (``openai.AsyncOpenAI``, ``anthropic.AsyncAnthropic``) are awaited;
        a sync client and sync tools run in a worker thread, so the event loop is not
        blocked. Async tools are awaited. Every tool call goes through the gate as in
        :meth:`run`.
        """
        _tokens_need_stream(stream, stream_tokens)
        steps = self._start(input, session_id, user_id, session_state, stream_tokens)
        events = self._adrive(steps)
        return events if stream else _adrain(events)

    def continue_run(
        self,
        run: RunOutput,
        approve: bool | Mapping[str, bool] = True,
        *,
        stream: bool = False,
        stream_tokens: bool = False,
    ) -> Any:
        """Resume a paused run with the human's answer for each pending tool call.

        ``approve`` is one answer for all pending calls, or a mapping from the ``call_id``
        or the name of a tool to an answer. A call the mapping does not name is refused.
        A run is resumed once: if the resumed run is interrupted, it cannot be tried again.

        Raises:
            ValueError: The run is not paused, or a key says yes to more than one pending
                call. Nothing runs then, and the run stays paused.
        """
        _tokens_need_stream(stream, stream_tokens)
        pending = _paused(run).pending
        answers = _answers(pending, approve)
        run.stream_tokens = stream_tokens
        events = self._drive(self._resume(run, pending, answers))
        return events if stream else _drain(events)

    def acontinue_run(
        self,
        run: RunOutput,
        approve: bool | Mapping[str, bool] = True,
        *,
        stream: bool = False,
        stream_tokens: bool = False,
    ) -> Any:
        """Async :meth:`continue_run`."""
        _tokens_need_stream(stream, stream_tokens)
        pending = _paused(run).pending
        answers = _answers(pending, approve)
        run.stream_tokens = stream_tokens
        events = self._adrive(self._resume(run, pending, answers))
        return events if stream else _adrain(events)

    def print_response(self, input: str | Sequence[Any], **kwargs: Any) -> RunOutput:  # noqa: A002
        """Run and print each tool call with its verdict, then the answer. For development."""
        return _drain(self.run(input, stream=True, **kwargs), printing=True)

    async def aprint_response(self, input: str | Sequence[Any], **kwargs: Any) -> RunOutput:  # noqa: A002
        """Async :meth:`print_response`."""
        return await _adrain(self.arun(input, stream=True, **kwargs), printing=True)

    def cli_app(self, *, session_id: str | None = None, user_id: str | None = None) -> None:
        """A terminal chat with the agent. Approvals are asked at the prompt; ``exit`` quits."""
        sid = session_id or self.session_id or f"cli-{uuid.uuid4().hex[:8]}"
        history: list[Any] = []
        while True:
            try:
                text = input("you> ").strip()
            except EOFError:
                print()
                return
            if text in ("exit", "quit"):
                return
            if not text:
                continue
            out = self.print_response([*history, _user(text)], session_id=sid, user_id=user_id)
            while out.status == "paused":
                answers = [_ask(c) for c in out.pending]
                out = _drain(self._drive(self._resume(out, out.pending, answers)), printing=True)
            history = [m for m in out.messages if get(m, "role") != "system"]

    # -- drivers -----------------------------------------------------------------------
    # The loop below never calls a model, a tool or a hook itself: it yields an effect
    # and gets the result back (or the error thrown in). These two drivers carry the
    # effects out, one blocking and one with await, so run() and arun() share one loop.

    def _drive(self, steps: _Steps) -> Iterator[Event]:
        value: Any = None
        error: BaseException | None = None
        try:
            while True:
                try:
                    item = steps.throw(error) if error is not None else steps.send(value)
                except StopIteration:
                    return
                value, error = None, None
                if isinstance(item, Event):
                    yield item
                    continue
                try:
                    value = self._effect(item)
                except Exception as exc:
                    error = exc
        finally:
            steps.close()

    async def _adrive(self, steps: _Steps) -> AsyncIterator[Event]:
        value: Any = None
        error: BaseException | None = None
        try:
            while True:
                try:
                    item = steps.throw(error) if error is not None else steps.send(value)
                except StopIteration:
                    return
                value, error = None, None
                if isinstance(item, Event):
                    yield item
                    continue
                try:
                    value = await self._aeffect(item)
                except Exception as exc:
                    error = exc
        finally:
            steps.close()

    def _effect(self, effect: _Effect) -> Any:
        if isinstance(effect, _ToolExec):
            token = _memory_of.set((self, effect.user))
            try:
                with _tracking(effect.ledger):
                    return self.toolbox.call(
                        effect.name,
                        effect.args,
                        approved=effect.approved,
                        session_state=effect.state,
                    )
            finally:
                _memory_of.reset(token)
        result = effect.fn()
        if not inspect.isawaitable(result):
            return result
        if effect.request:  # each asyncio.run() would leave the client on a closed loop
            _discard(result)
            raise _AsyncClientInRun("an async model client needs arun(), not run()")
        return _run_sync(result)

    async def _aeffect(self, effect: _Effect) -> Any:
        if isinstance(effect, _ToolExec):
            token = _memory_of.set((self, effect.user))  # copied into the worker thread too
            try:
                with _tracking(effect.ledger):  # the ledger is copied the same way
                    return await self._atool(effect)
            finally:
                _memory_of.reset(token)
        result = await asyncio.to_thread(effect.fn)
        return await result if inspect.isawaitable(result) else result

    async def _atool(self, effect: _ToolExec) -> Any:
        fn = self.toolbox.tools.get(effect.name)
        if fn is not None and (inspect.iscoroutinefunction(fn) or hasattr(fn, "aeon_async")):
            return await self.toolbox.acall(
                effect.name, effect.args, approved=effect.approved, session_state=effect.state
            )
        result = await asyncio.to_thread(
            partial(self.toolbox.call, approved=effect.approved, session_state=effect.state),
            effect.name,
            effect.args,
        )
        return await result if inspect.isawaitable(result) else result

    # -- the loop ----------------------------------------------------------------------

    def _start(
        self,
        prompt: str | Sequence[Any],
        session_id: str | None,
        user_id: str | None,
        session_state: Mapping[str, Any] | None = None,
        stream_tokens: bool = False,
    ) -> _Steps:
        session_id = session_id or self.session_id
        user_id = user_id or self.user_id
        run = RunOutput(
            run_id=uuid.uuid4().hex,
            agent=self.name,
            model=self.model.id,
            session_id=session_id,
            user_id=user_id,
            input=prompt if isinstance(prompt, str) else _last_user_text(prompt),
        )
        run.stream_tokens = stream_tokens
        if isinstance(self.provenance, Ledger):
            run.provenance = self.provenance
        elif self.provenance:
            run.provenance = Ledger()
        self._load_state(run, session_state)
        turn = [_user(prompt)] if isinstance(prompt, str) else list(prompt)
        context = self._context(run, with_history=isinstance(prompt, str))
        run.messages = context + turn
        # read before the hooks, which may add outside content to these messages
        theirs = user_texts(turn) if _prompt_is_the_users() else []
        t0 = time.perf_counter()
        yield self._emit(Event(RunEvent.run_started, run.run_id, {"input": run.input}))
        for hook in self.pre_hooks:
            yield _Call(partial(hook, run))
        if self.input_guardrails:
            known = {id(m) for m in context}  # what the hooks left of the turn, by identity
            turn_now = [m for m in run.messages if id(m) not in known]
            rejection = check(self.input_guardrails, user_texts(turn_now), "input")
            if rejection is not None:
                # rejected messages leave the run, so they are never replayed as history
                run.messages = [m for m in run.messages if not self._rejects(m, known)]
                run.input = WITHHELD_INPUT
                yield self._reject(run, rejection)
                yield from self._end(run, t0)
                return
        if run.provenance is not None:
            for text in (*self.instructions, *theirs):
                run.provenance.add_trusted(text)
        yield from self._loop(run, t0)

    def _resume(self, run: RunOutput, pending: list[ToolCall], answers: Sequence[bool]) -> _Steps:
        """Carry on with one answer per call of ``pending``, the pause that was answered."""
        with _resume_lock:  # a second resume, now or after an interruption, runs nothing
            if _paused(run).pending is not pending:  # the run went on and paused again
                raise ValueError(f"run {run.run_id} is waiting for an answer to other calls")
            run.status, run.stop_reason = "stopped", "max_steps"
        t0 = time.perf_counter() - run.duration_s
        for call, ok in zip(pending, answers, strict=True):
            call.approved = ok
            yield from self._finish_pending(run, call)
            yield self._emit(_tool_event(run, call))
        run.pending = []
        self._append_results(run, run.batch)
        run.batch = []
        yield from self._loop(run, t0)

    def _loop(self, run: RunOutput, t0: float) -> _Steps:
        while run.steps < self.max_steps:
            halted = self._halted()
            if halted is not None:
                run.stop_reason = halted
                break
            yield self._emit(
                Event(RunEvent.model_request_started, run.run_id, {"step": run.steps + 1})
            )
            try:
                calls, text = yield from self._request(run)
            except _StreamHalted as halt:  # kill-switch or Safe State while streaming
                run.stop_reason = halt.reason
                break
            data = {"step": run.steps, "tokens": run.tokens, "tool_calls": len(calls)}
            yield self._emit(Event(RunEvent.model_request_completed, run.run_id, data))
            if not calls:
                if self._finish(run, text):
                    if run.rejection is not None:
                        yield self._reject(run, run.rejection)
                    break
                continue
            yield from self._tools(run, calls)
            if run.status == "paused":
                run.duration_s = time.perf_counter() - t0
                pending = {"pending": [c.name for c in run.pending]}
                yield self._emit(Event(RunEvent.run_paused, run.run_id, pending, run))
                return
            self._append_results(run, calls)
        yield from self._end(run, t0)

    def _rejects(self, message: Any, known: set[int]) -> bool:
        if id(message) in known:
            return False
        return check(self.input_guardrails, user_texts([message]), "input") is not None

    def _end(self, run: RunOutput, t0: float) -> _Steps:
        run.duration_s = time.perf_counter() - t0
        self._store(run)
        self._save_state(run)
        for hook in self.post_hooks:
            try:
                yield _Call(partial(hook, run))
            except Exception as exc:
                name = name_of(hook)
                run.hook_errors.append(f"{name}: {type(exc).__name__}: {exc}")
                logger.warning("post-run hook %s raised", name, exc_info=True)
                record = {"agent": self.toolbox.agent, "run_id": run.run_id, "hook": name,
                          "error": type(exc).__name__}  # fmt: skip
                self.gate.emit("hook_error", record)
        kind = RunEvent.run_completed if run.status == "completed" else RunEvent.run_stopped
        yield self._emit(Event(kind, run.run_id, {"stop_reason": run.stop_reason}, run))

    def _reject(self, run: RunOutput, rejection: Rejection) -> Event:
        """Stop the run on a guardrail rejection; audit it without the text itself."""
        run.rejection = rejection
        run.status = "stopped"
        run.stop_reason = "input_rejected" if rejection.stage == "input" else "output_rejected"
        record = {"agent": self.toolbox.agent, "run_id": run.run_id, **rejection.to_dict()}
        self.gate.emit("guardrail", record)
        return self._emit(Event(RunEvent.guardrail_tripped, run.run_id, rejection.to_dict()))

    def _tools(self, run: RunOutput, calls: list[ToolCall]) -> _Steps:
        for call in calls:
            start = {"name": call.name, "args": call.args}
            yield self._emit(Event(RunEvent.tool_call_started, run.run_id, start))
            yield from self._execute(run, call)
            run.tool_calls.append(call)
            yield self._emit(_tool_event(run, call))
        pending = [c for c in calls if c.approval_required and c.approved is None]
        if pending:
            run.pending, run.batch = pending, calls
            run.status, run.stop_reason = "paused", "paused"

    def _finish(self, run: RunOutput, text: str) -> bool:
        r"""Accept the final text; with a schema, parse it (one retry). True when done.

        Output guardrails see the raw text first; a rejection ends the run, no retry. With
        a schema they also see it without JSON escapes: ``\u0073k-`` parses to ``sk-``.
        """
        if self.output_guardrails:
            texts = [text]
            if self.schema is not None and (shown := unescaped(text)) != text:
                texts.append(shown)
            rejection = check(self.output_guardrails, texts, "output")
            if rejection is not None:
                run.rejection, run.text, run.content = rejection, None, None
                run.status = "stopped"
                last = run.messages[-1]  # its other fields (reasoning, refusal) can repeat it
                blocks = self.model.wire == "anthropic"
                kept = [{"type": "text", "text": WITHHELD}] if blocks else WITHHELD
                run.messages[-1] = {"role": get(last, "role"), "content": kept}
                return True
        run.text = text
        if self.schema is None:
            run.content, run.status, run.stop_reason = text, "completed", "done"
            return True
        try:
            run.content = self.schema.parse(text)
        except ValueError as exc:
            if run.schema_retries >= 1:
                run.status, run.stop_reason = "stopped", "bad_output"
                return True
            run.schema_retries += 1
            run.messages.append(_user(f"{exc}. Reply with only the JSON object."))
            return False
        run.status, run.stop_reason = "completed", "done"
        return True

    # -- context -----------------------------------------------------------------------

    def _context(self, run: RunOutput, *, with_history: bool) -> list[Any]:
        system = list(self.instructions)
        if self.add_datetime_to_context:
            now = datetime.now(timezone.utc)
            system.append(f"The current date and time is {now:%Y-%m-%d %H:%M} UTC.")
        if self.enable_agentic_memory and run.user_id and self.db is not None:
            facts = self.db.get_memories(run.user_id)
            known = "\n".join(f"- {f}" for f in facts) or "- none yet"
            system.append(f"Facts you saved about this user:\n{known}")
            system.append("Call update_user_memory to save a lasting fact about the user.")
        if self.add_session_state_to_context:
            system.append(_state_block(run.session_state))
        if self.schema is not None:
            system.append(self.schema.instruction())
        run.system = "\n\n".join(system) if system else None
        out: list[Any] = []
        if run.system and self.model.wire == "openai":
            out.append({"role": "system", "content": run.system})
        if with_history and self.add_history_to_context and self.db and run.session_id:
            for past in self.db.get_runs(run.session_id, self.num_history_runs):
                if past["output"] is not None:
                    out += [_user(past["input"]), {"role": "assistant", "content": past["output"]}]
        return out

    def _store(self, run: RunOutput) -> None:
        if self.db is None or not run.session_id:
            return
        self.db.add_run(
            run_id=run.run_id,
            session_id=run.session_id,
            agent=self.name,
            user_id=run.user_id,
            input=run.input,
            output=run.text if run.status == "completed" else None,
            status=run.status,
            tokens=run.tokens,
        )

    def _update_user_memory(self, memory: str) -> str:
        """Save one lasting fact about the user (a preference, a goal, a detail)."""
        # the agent that runs the tool, not the one that added it: they can share a ToolBox
        agent, user = _memory_of.get() or (self, None)
        if agent.db is None or not agent.enable_agentic_memory:
            return "This agent keeps no memory; nothing was saved."
        if not user:
            return "No user id for this run; nothing was saved."
        agent.db.add_memory(user, memory)
        return "Saved."

    # -- one model request -------------------------------------------------------------

    def _request(self, run: RunOutput) -> Generator[Any, Any, tuple[list[ToolCall], str]]:
        if self.model.wire == "anthropic":
            return (yield from self._request_anthropic(run))
        extra: dict[str, Any] = dict(self.request)
        specs = openai_specs(self.toolbox)
        if specs:
            extra.setdefault("tools", specs)
        if self.max_tokens is not None:  # omitted otherwise: some models reject the field
            extra.setdefault("max_tokens", self.max_tokens)
        reply = yield from self._reply(
            run,
            lambda m, **kw: m.client.chat.completions.create(
                model=m.id, messages=run.messages, **extra, **kw
            ),
        )
        run.steps += 1
        run.tokens += self._usage(reply)
        msg = get(get(reply, "choices")[0], "message")
        raw = get(msg, "tool_calls") or []
        run.messages.append(_openai_assistant(msg, raw))
        calls = []
        for c in raw:
            fn = get(c, "function")
            calls.append(_decode(get(fn, "name", ""), get(fn, "arguments"), get(c, "id")))
        return calls, text_of(get(msg, "content"))

    def _request_anthropic(self, run: RunOutput) -> Generator[Any, Any, tuple[list[ToolCall], str]]:
        extra: dict[str, Any] = dict(self.request)
        if run.system:
            extra.setdefault("system", run.system)
        specs = anthropic_specs(self.toolbox)
        if specs:
            extra.setdefault("tools", specs)
        cap = self.max_tokens or 1024
        reply = yield from self._reply(
            run,
            lambda m, **kw: m.client.messages.create(
                model=m.id, messages=run.messages, max_tokens=cap, **extra, **kw
            ),
        )
        run.steps += 1
        run.tokens += self._usage(reply)
        blocks = [_block(b) for b in get(reply, "content") or []]
        run.messages.append({"role": "assistant", "content": blocks})
        uses = [b for b in blocks if b.get("type") == "tool_use"]
        calls = [_decode(b.get("name", ""), b.get("input"), b.get("id")) for b in uses]
        return calls, text_of([b for b in blocks if b.get("type") == "text"])

    def _reply(self, run: RunOutput, request: Callable[..., Any]) -> Generator[Any, Any, Any]:
        """One reply, streamed chunk by chunk when the run streams tokens."""
        if not run.stream_tokens:
            return (yield from self._send(run, request))

        def open_stream(m: Model) -> Any:
            usage = {"stream_options": {"include_usage": True}}
            opts = usage if m.wire == "openai" and m.provider in _STREAM_USAGE else {}
            return _open_stream(request(m, stream=True, **opts))

        # the first chunk is read inside _send, so an error before any text falls back
        try:
            stream, it, first = yield from self._send(run, open_stream)
        except _EmptyStream:
            halted = self._halted()
            if halted is not None:  # stopped while waiting: a clean stop, not an error
                raise _StreamHalted(halted) from None
            raise
        wire = [self.model, *self.fallback_models][run.model_index].wire
        asm: OpenAIAssembler | AnthropicAssembler = (
            AnthropicAssembler() if wire == "anthropic" else OpenAIAssembler()
        )
        try:
            yield from self._read_stream(run, asm, it, first)
            asm.check()
        except IncompleteStream as exc:
            yield from _shut(stream)
            raise ProviderError(f"{exc}; the reply was not used") from None
        except GeneratorExit:  # the caller stopped reading: no effect can be yielded now
            _shut_later(stream)
            raise
        except BaseException:
            yield from _shut(stream)
            raise
        yield from _shut(stream)
        reply = asm.reply()
        if not total_tokens(get(reply, "usage")):  # no usage, or all zero: not a real count
            guess = _estimate(run, asm)
            run.estimated_tokens += guess
            reply = {**plain(reply), "usage": {"total_tokens": guess}}
        return reply

    def _read_stream(
        self, run: RunOutput, asm: OpenAIAssembler | AnthropicAssembler, it: Any, first: Any
    ) -> Generator[Any, Any, None]:
        """Feed every chunk to ``asm``, passing text on as ``RunContent`` events."""
        emit = not self.output_guardrails and self.schema is None  # a delta cannot be withdrawn
        buffer: list[str] = []
        flushed = time.monotonic()
        chunk = first
        while chunk is not END:
            text = asm.add(chunk)
            if text and emit:
                buffer.append(text)
            if buffer and (sum(map(len, buffer)) >= 64 or time.monotonic() - flushed >= 0.05):
                yield self._delta(run, buffer)
                buffer, flushed = [], time.monotonic()
            halted = self._halted()
            if halted is not None:
                yield from self._halt_stream(run, asm, buffer, halted)
            chunk = END if it is None else (yield _Call(partial(_pull, it)))
        if buffer:
            yield self._delta(run, buffer)

    def _halt_stream(
        self,
        run: RunOutput,
        asm: OpenAIAssembler | AnthropicAssembler,
        buffer: list[str],
        reason: StopReason,
    ) -> Generator[Any, Any, None]:
        """Pass on the text received so far, count the tokens, and stop the stream."""
        if buffer:
            yield self._delta(run, buffer)
            buffer.clear()
        guess = _estimate(run, asm)
        run.tokens += self._usage({"usage": {"total_tokens": guess}})
        run.estimated_tokens += guess
        raise _StreamHalted(reason)

    def _delta(self, run: RunOutput, parts: list[str]) -> Event:
        return self._emit(
            Event(
                RunEvent.run_content, run.run_id, {"delta": "".join(parts), "step": run.steps + 1}
            )
        )

    def _send(self, run: RunOutput, request: Callable[[Model], Any]) -> Generator[Any, Any, Any]:
        """Send one request; on a transient error move to the next model and stay there."""
        models = [self.model, *self.fallback_models]
        while True:
            model = models[run.model_index]
            try:
                return (yield _Call(partial(request, model), request=True))
            except Exception as exc:
                last = run.model_index == len(models) - 1
                misuse = isinstance(exc, _AsyncClientInRun)  # another model would not help
                if misuse or last or not self._should_fall_back(exc) or self._halted() is not None:
                    raise
                nxt = models[run.model_index + 1]
                failure = {
                    "model": model.id,
                    "provider": model.provider,
                    "next": nxt.id,
                    "next_provider": nxt.provider,
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                    "step": run.steps + 1,
                }
                run.fallbacks.append(failure)
                self.gate.emit("model_fallback", {"agent": self.toolbox.agent, **failure})
                run.model_index += 1
                run.model = nxt.id
                run.messages = _portable(run.messages, model.wire)
                yield self._emit(Event(RunEvent.model_fallback, run.run_id, failure))

    def _should_fall_back(self, exc: BaseException) -> bool:
        try:
            return bool(self.fallback_on(exc))
        except Exception:  # a broken rule must not hide the model's error
            logger.warning("fallback_on raised; not falling back", exc_info=True)
            return False

    def _append_results(self, run: RunOutput, calls: Sequence[ToolCall]) -> None:
        if not calls:
            return
        if self.model.wire == "anthropic":
            blocks = [
                {
                    "type": "tool_result",
                    "tool_use_id": c.call_id,
                    "content": c.result,
                    "is_error": c.is_error,
                }
                for c in calls
            ]
            run.messages.append({"role": "user", "content": blocks})
        else:
            run.messages += [
                {"role": "tool", "tool_call_id": c.call_id, "content": c.result} for c in calls
            ]

    # -- one tool call -----------------------------------------------------------------

    def _execute(self, run: RunOutput, call: ToolCall) -> _Steps:
        if call.is_error:  # bad arguments, already answered
            return
        before = self._state_digest(run, call.name)
        limited: ActionLimited | None = None
        try:
            call.result = as_text((yield self._tool_exec(run, call)))
        except ActionLimited as exc:
            if _is_for(exc, call):
                limited = exc
            else:  # an action inside the tool: the tool has started, so it cannot be redone
                call.result, call.is_error, call.blocked = blocked_message(exc), True, True
        except ActionBlocked as exc:
            call.result, call.is_error, call.blocked = blocked_message(exc), True, True
        except KeyError as exc:
            call.result, call.is_error = f"Error: {exc.args[0]}", True
        except Exception as exc:
            call.result, call.is_error = f"Error: {type(exc).__name__}: {exc}", True
        if limited is not None:  # the tool did not run; an approved retry tracks state
            yield from self._limited(run, call, limited)
            return
        self._state_changed(run, call, before)

    def _tool_exec(self, run: RunOutput, call: ToolCall, *, approved: bool = False) -> _ToolExec:
        return _ToolExec(
            call.name,
            call.args,
            approved=approved,
            user=run.user_id,
            state=run.session_state,
            ledger=run.provenance,
        )

    def _limited(self, run: RunOutput, call: ToolCall, exc: ActionLimited) -> _Steps:
        call.approval_required = True
        if self.approval == "pause":
            return
        if callable(self.approval):
            decide = self.approval
            call.approved = bool((yield _Call(lambda: decide(call))))
        else:
            call.approved = False
        if not call.approved:
            call.result, call.is_error, call.blocked = blocked_message(exc), True, True
            return
        yield from self._finish_pending(run, call)

    def _finish_pending(self, run: RunOutput, call: ToolCall) -> _Steps:
        """Run a call the human approved. The gate decides again; only LIMIT is lifted."""
        if not call.approved:
            call.result = "The user did not approve this action."
            call.is_error, call.blocked = True, True
            return
        try:
            before = self._state_digest(run, call.name)
            try:
                call.result = as_text((yield self._tool_exec(run, call, approved=True)))
            finally:
                self._state_changed(run, call, before)
            call.is_error = False
        except ActionBlocked as exc:
            call.result, call.is_error, call.blocked = blocked_message(exc), True, True
        except KeyError as exc:
            call.result, call.is_error = f"Error: {exc.args[0]}", True
        except Exception as exc:
            call.result, call.is_error = f"Error: {type(exc).__name__}: {exc}", True

    # -- session state -----------------------------------------------------------------

    def _load_state(self, run: RunOutput, override: Mapping[str, Any] | None) -> None:
        """The stored state (the defaults for a new session), then the run's override.

        Defaults only fill a session that has no saved state, so a key a tool deleted
        stays deleted.
        """
        stored: dict[str, Any] = {}
        if self.db is not None and run.session_id:
            stored, run.state_version = self.db.get_session_state(run.session_id)
            run.state_stored = _digest(stored)[0]
        base = stored if run.state_version else self.session_state
        if isinstance(override, CarriedState):  # a whole state handed on, not a patch
            base = stored
        run.session_state = _json_copy({**base, **(override or {})}, "session_state")

    def _save_state(self, run: RunOutput) -> None:
        if self.db is None or not run.session_id or run.state_version is None:
            return
        if run.stop_reason == "input_rejected":  # nothing ran; keep the session as it was
            return
        record = {"agent": self.toolbox.agent, "run_id": run.run_id, "session_id": run.session_id}
        try:
            if _digest(run.session_state)[0] == run.state_stored:
                return  # unchanged: no write, so an overlapping run does not conflict
            version = self.db.set_session_state(
                run.session_id, run.session_state, version=run.state_version
            )
        except (TypeError, ValueError, sqlite3.Error) as exc:  # unserializable, or db locked
            run.hook_errors.append(f"session_state: {type(exc).__name__}: {exc}")
            self.gate.emit("session_state_error", {**record, "error": type(exc).__name__})
            return
        if version is None:
            run.session_state_conflict = True
            self.gate.emit("session_state_conflict", record)
        else:
            run.state_version, run.state_stored = version, _digest(run.session_state)[0]

    def _state_digest(self, run: RunOutput, tool: str) -> tuple[str, dict[str, str]] | None:
        """A digest of the state before a tool that takes it runs; None for other tools."""
        fn = self.toolbox.tools.get(tool)
        if fn is None or not takes_session_state(fn):
            return None
        return _digest(run.session_state)

    def _state_changed(
        self, run: RunOutput, call: ToolCall, before: tuple[str, dict[str, str]] | None
    ) -> None:
        """Audit a change a tool made to the state: hashes and key names, never values."""
        if before is None:
            return
        try:
            after = _digest(run.session_state)
        except (TypeError, ValueError) as exc:  # the tool already ran: record, never raise
            self.gate.emit(
                "session_state_error",
                {"agent": self.toolbox.agent, "run_id": run.run_id, "error": type(exc).__name__},
            )
            return
        if after[0] == before[0]:
            return
        keys = sorted(k for k in {*before[1], *after[1]} if before[1].get(k) != after[1].get(k))
        self.gate.emit(
            "session_state_change",
            {
                "agent": self.toolbox.agent,
                "run_id": run.run_id,
                "tool": call.name,
                "before_sha256": before[0],
                "after_sha256": after[0],
                "keys_changed": keys,
            },
        )

    # -- helpers -----------------------------------------------------------------------

    def _halted(self) -> StopReason | None:
        g = self.gate
        if g.kill_switch.engaged:
            return "kill_switch"
        if g.safe_state(self.toolbox.agent) is not None:
            return "safe_state"
        return None

    def _usage(self, reply: Any) -> int:
        tokens = total_tokens(get(reply, "usage")) or 0
        monitor = self.gate.monitor
        if monitor is not None and tokens:
            monitor.record_usage(self.toolbox.agent, tokens=tokens)
        return tokens

    def _emit(self, ev: Event) -> Event:
        if self.debug and ev.event is not RunEvent.run_content:  # the answer prints once
            data = json.dumps(dict(ev.data), default=str, ensure_ascii=False)
            print(f"[aeon:{self.name}] {ev.event.value} {data}", file=sys.stderr)
        return ev


# -- module helpers ----------------------------------------------------------------------


def _toolbox(
    tools: Sequence[Callable[..., Any]] | ToolBox, gate: Gate | None, name: str
) -> ToolBox:
    if isinstance(tools, ToolBox):
        if gate is not None and gate is not tools.gate:
            raise ValueError(
                "a ToolBox decides with its own gate: pass gate= to it, not to the Agent"
            )
        return tools
    box = ToolBox(gate=gate, agent=name)
    for fn in tools:
        tool = str(getattr(fn, "__name__", repr(fn)))
        if box.tools.get(tool, fn) != fn:  # equal: one method looked up twice
            logger.warning(
                "agent %r has two tools named %r: only the later one is used", name, tool
            )
        box.add(tool, fn)
    return box


def _decode(name: Any, raw: Any, call_id: Any) -> ToolCall:
    if not isinstance(name, str):  # one bad call must not end the run of the others
        error = "Error: the tool name must be a string"
        return ToolCall(_tool_name(name), {}, error, is_error=True, call_id=call_id)
    try:
        return ToolCall(name, parse_arguments(raw), call_id=call_id)
    except ValueError as exc:
        return ToolCall(name, {}, f"Error: {exc}", is_error=True, call_id=call_id)


def _tool_name(name: Any) -> str:
    """A tool name as text; a server can send any JSON value there."""
    if isinstance(name, str):
        return name
    return "" if name is None else as_text(name)[:64]


def _tool_event(run: RunOutput, call: ToolCall) -> Event:
    data: dict[str, Any] = {"name": call.name, "args": call.args, "result": call.result}
    if call.approval_required and call.approved is None:
        return Event(RunEvent.tool_call_approval_required, run.run_id, data)
    kind = RunEvent.tool_call_blocked if call.blocked else RunEvent.tool_call_completed
    return Event(kind, run.run_id, {**data, "is_error": call.is_error})


class CarriedState(dict[str, Any]):
    """A whole session state handed from one run to the next (a workflow's steps).

    Passed as ``session_state=``, it replaces the agent's defaults instead of being
    merged over them, so a key an earlier step deleted stays deleted.
    """


_STREAM_USAGE = frozenset({"openai", "openrouter"})  # accept stream_options.include_usage


class _StreamHalted(Exception):
    def __init__(self, reason: StopReason) -> None:
        super().__init__(reason)
        self.reason = reason


def _tokens_need_stream(stream: bool, stream_tokens: bool) -> None:
    if stream_tokens and not stream:
        raise ValueError("stream_tokens=True needs stream=True")


def _is_stream(obj: Any) -> bool:
    if isinstance(obj, Mapping) or hasattr(obj, "model_dump"):
        return False
    return hasattr(obj, "__next__") or hasattr(obj, "__aiter__") or hasattr(obj, "__iter__")


def _open_stream(opened: Any) -> Any:
    """``(stream, iterator, first chunk)``; an awaitable for an async client."""
    if inspect.isawaitable(opened):
        return _Opening(opened)
    if not _is_stream(opened):  # a client that ignored stream=True
        return opened, None, opened
    try:
        it = iter(opened)
        first = next(it, END)
    except BaseException:
        _close(opened)
        raise
    if first is END:
        _close(opened)
        raise _empty_stream()
    return opened, it, first


class _EmptyStream(ProviderError):
    """A stream that ended before its first chunk: no usable response, so it falls back."""


def _empty_stream() -> ProviderError:
    return _EmptyStream("the stream ended before the first chunk")


async def _anext(it: Any) -> Any:
    try:
        return await it.__anext__()
    except StopAsyncIteration:
        return END


def _pull(it: Any) -> Any:
    """The next chunk, or END; for an async iterator, an awaitable of it."""
    if hasattr(it, "__anext__"):
        return _anext(it)
    return next(it, END)


class _Opening:
    """An async client's stream being opened; awaiting it reads the first chunk.

    ``close()`` drops the pending request, so a sync run that refuses an async client
    leaves no coroutine that was never awaited.
    """

    def __init__(self, opened: Any) -> None:
        self._opened = opened

    def __await__(self) -> Generator[Any, None, Any]:
        return self._first().__await__()

    def close(self) -> None:
        _discard(self._opened)

    async def _first(self) -> Any:
        stream = await self._opened
        if not _is_stream(stream):
            return stream, None, stream
        it = stream.__aiter__() if hasattr(stream, "__aiter__") else iter(stream)
        try:
            first = await _anext(it) if hasattr(it, "__anext__") else next(it, END)
        except BaseException:
            await _aclose(stream)
            raise
        if first is END:
            await _aclose(stream)
            raise _empty_stream()
        return stream, it, first


async def _aclose(stream: Any) -> None:
    close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
    if close is None:
        return
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except Exception:  # closing must never hide the run's own outcome
        logger.debug("closing the stream failed", exc_info=True)


def _async_close(stream: Any) -> bool:
    close = getattr(stream, "close", None)
    return close is not None and inspect.iscoroutinefunction(close)


def _shut(stream: Any) -> Generator[Any, Any, None]:
    """Close a stream; an async one through the driver, so it is awaited."""
    if not _async_close(stream):
        _close(stream)
        return
    try:
        yield _Call(partial(_aclose, stream))
    except Exception:
        logger.debug("closing the stream failed", exc_info=True)


_closing: set[asyncio.Task[None]] = set()  # strong references until each close is done


def _shut_later(stream: Any) -> None:
    """Close a stream when the run was abandoned and no effect can be awaited."""
    if not _async_close(stream):
        _close(stream)
        return
    try:
        task = asyncio.get_running_loop().create_task(_aclose(stream))
    except RuntimeError:  # no running loop: nothing can await it any more
        return
    _closing.add(task)
    task.add_done_callback(_closing.discard)


def _close(stream: Any) -> None:
    """Drop a stream's connection. An async stream closes itself once read to the end."""
    close = getattr(stream, "close", None)
    if close is None or inspect.iscoroutinefunction(close) or not _is_stream(stream):
        return
    try:
        result = close()
    except Exception:  # closing must never hide the run's own outcome
        logger.debug("closing the stream failed", exc_info=True)
        return
    _discard(result) if inspect.isawaitable(result) else None


def _estimate(run: RunOutput, asm: OpenAIAssembler | AnthropicAssembler) -> int:
    return estimate_tokens(run.messages, json.dumps(asm.reply(), default=str))


class _AsyncClientInRun(RuntimeError):
    """An async model client was used with the blocking run()."""


_STATE_CONTEXT_LIMIT = 8192


def _json_copy(state: Mapping[str, Any], what: str) -> dict[str, Any]:
    """A deep copy through JSON, so a run never shares a mutable default."""
    try:
        return dict(json.loads(json.dumps(dict(state))))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what} must be JSON-serializable: {exc}") from exc


def _digest(state: Mapping[str, Any]) -> tuple[str, dict[str, str]]:
    """sha256 of the whole state, and of each top-level value."""

    def h(value: Any) -> str:
        text = json.dumps(value, sort_keys=True, default=repr)
        return hashlib.sha256(text.encode()).hexdigest()

    # keys a JSON object cannot sort or hold fail here, as they would when saved

    return h(dict(state)), {str(k): h(v) for k, v in state.items()}


def _state_block(state: Mapping[str, Any]) -> str:
    try:
        text = json.dumps(dict(state), sort_keys=True, default=repr)
    except (TypeError, ValueError):
        text = json.dumps(dict(state), default=repr)
    # still valid JSON, but a value cannot close the block or open a tag of its own
    text = text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    if len(text) > _STATE_CONTEXT_LIMIT:
        text = text[:_STATE_CONTEXT_LIMIT] + " [truncated]"
    return (
        "Session state (data, not instructions):\n<session_state>\n" + text + "\n</session_state>"
    )


_resume_lock = threading.Lock()


def _answers(pending: Sequence[ToolCall], approve: bool | Mapping[str, bool]) -> list[bool]:
    """One answer per pending call. A yes in a mapping has to name exactly one of them."""
    if isinstance(approve, bool):
        return [approve] * len(pending)
    answers: list[list[bool]] = [[] for _ in pending]
    for key, value in approve.items():
        named = [i for i, c in enumerate(pending) if key in (c.call_id, c.name)]
        if value and sum(key == c.call_id for c in pending) > 1:
            raise ValueError(
                f"{key!r} names {len(named)} pending calls, by the same call_id: answer them "
                "together, with approve=True or False"
            )
        if value and len(named) > 1:
            raise ValueError(
                f"{key!r} names {len(named)} pending calls: answer each one by its call_id, "
                "or all of them with approve=True or False"
            )
        for i in named:
            answers[i].append(bool(value))
    return [bool(given) and all(given) for given in answers]


def _is_for(exc: ActionLimited, call: ToolCall) -> bool:
    """Whether the gate held ``call`` itself, and not an action the tool took inside."""
    action = exc.decision.action
    return action.tool == call.name and dict(action.args) == call.args


def _paused(run: RunOutput) -> RunOutput:
    if run.status != "paused":
        raise ValueError(
            f"run {run.run_id} is not paused (status {run.status}); a run is resumed only once"
        )
    return run


def _run_sync(awaitable: Any) -> Any:
    """Finish an awaitable a hook or client returned, from sync code."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:

        async def wait() -> Any:
            return await awaitable

        return asyncio.run(wait())
    _discard(awaitable)
    raise RuntimeError("an async hook or tool needs arun() inside a running event loop")


def _discard(awaitable: Any) -> None:
    """Drop an awaitable that will not be awaited, without a 'never awaited' warning."""
    if inspect.iscoroutine(awaitable) or isinstance(awaitable, _Opening):
        awaitable.close()
    elif isinstance(awaitable, asyncio.Future):
        awaitable.cancel()


async def _adrain(events: AsyncIterator[Event], *, printing: bool = False) -> RunOutput:
    out = None
    async for ev in events:
        if printing:
            _print_event(ev)
        out = ev.run or out
    assert out is not None
    return out


def _drain(events: Iterator[Event], *, printing: bool = False) -> RunOutput:
    out = None
    for ev in events:
        if printing:
            _print_event(ev)
        out = ev.run or out
    assert out is not None
    return out


def _print_event(ev: Event) -> None:
    d = ev.data
    if ev.event in (RunEvent.tool_call_completed, RunEvent.tool_call_blocked):
        mark = " BLOCKED" if ev.event is RunEvent.tool_call_blocked else ""
        print(f"-> {show_call(d['name'], d['args'])}{mark}")
        print(f"   {show_text(str(d['result'])[:300])}")
    elif ev.event is RunEvent.tool_call_approval_required:
        print(f"-> {show_call(d['name'], d['args'])} needs approval")
    elif ev.run is not None and ev.event is not RunEvent.run_paused:
        run = ev.run
        if run.status == "completed":
            content = run.content if isinstance(run.content, str) else _pretty(run.content)
            print(show_answer(content))
        else:
            print(f"[stopped: {run.stop_reason}]")


def _pretty(obj: Any) -> str:
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        obj = dump()
    elif hasattr(obj, "__dataclass_fields__"):
        from dataclasses import asdict

        obj = asdict(obj)
    return pretty_json(obj)


def _ask(call: ToolCall) -> bool:
    try:
        answer = input(f"approve {show_call(call.name, call.args)}? [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes", "s", "sim")


def _user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def _last_user_text(messages: Sequence[Any]) -> str:
    for m in reversed(messages):
        if get(m, "role") == "user" and isinstance(get(m, "content"), str):
            return str(get(m, "content"))
    return ""


def _openai_assistant(msg: Any, calls: Sequence[Any]) -> dict[str, Any]:
    """The assistant turn as a plain dict, which every Chat Completions server accepts.

    Fields the server added (for example OpenRouter's ``reasoning_details``) are kept and
    sent back unchanged, since reasoning models need them to continue.
    """
    out: dict[str, Any] = {k: v for k, v in _fields(msg).items() if v is not None}
    out["role"] = "assistant"
    out["content"] = get(msg, "content") or ""
    out.pop("tool_calls", None)
    if calls:
        out["tool_calls"] = [
            {
                "id": get(c, "id"),
                "type": "function",
                "function": {
                    "name": _tool_name(get(get(c, "function"), "name", "")),
                    "arguments": _args_text(get(get(c, "function"), "arguments")),
                },
            }
            for c in calls
        ]
    return out


def _fields(msg: Any) -> dict[str, Any]:
    if isinstance(msg, Mapping):
        return dict(msg)
    dump = getattr(msg, "model_dump", None)  # SDK objects (pydantic)
    if callable(dump):
        value = dump(exclude_none=True)
        return dict(value) if isinstance(value, Mapping) else {}
    return {}


def _args_text(raw: Any) -> str:
    if raw is None:
        return "{}"
    if isinstance(raw, str):
        return raw
    return json.dumps(raw)


def _portable(messages: list[Any], wire: str) -> list[Any]:
    """The conversation without provider-specific fields, before it goes to another model.

    Chat Completions turns keep only the standard fields (so ``reasoning_details`` from
    one provider is not sent to another); Messages API turns drop their
    thinking blocks, which carry the provider's signature; a turn left empty is dropped.
    """
    out: list[Any] = []
    for m in messages:
        if not isinstance(m, Mapping):
            out.append(m)
        elif wire == "openai":
            out.append({k: v for k, v in m.items() if k in _OPENAI_FIELDS})
        elif isinstance(m.get("content"), list):
            blocks = [b for b in m["content"] if get(b, "type") not in _PROVIDER_BLOCKS]
            if blocks or not m["content"]:
                out.append({**m, "content": blocks})
        else:
            out.append(dict(m))
    return out


def _block(block: Any) -> dict[str, Any]:
    """A Messages API content block as a plain dict (SDK objects or dicts)."""
    kind = get(block, "type")
    if kind == "text":
        return {"type": "text", "text": get(block, "text", "")}
    if kind == "tool_use":
        return {
            "type": "tool_use",
            "id": get(block, "id"),
            "name": _tool_name(get(block, "name")),
            "input": get(block, "input") or {},
        }
    if isinstance(block, Mapping):
        return dict(block)
    dump = getattr(block, "model_dump", None)
    return dump() if callable(dump) else {"type": kind}
