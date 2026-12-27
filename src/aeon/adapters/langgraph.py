"""Guard LangChain / LangGraph tools so every invocation passes the gate.

Nothing is imported from ``langchain`` here. A tool is anything with ``name`` and
``invoke`` / ``ainvoke``, or a plain callable.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from aeon.axioms import Action, Gate, enforce

logger = logging.getLogger(__name__)

# Ways to run a tool that go through the original object, so the proxy cannot gate them.
_UNGATED = frozenset(
    {
        "batch",
        "abatch",
        "batch_as_completed",
        "abatch_as_completed",
        "stream",
        "astream",
        "astream_events",
        "astream_log",
        "transform",
        "atransform",
        "func",
        "coroutine",
        "_run",
        "_arun",
    }
)


def _args_of(value: Any) -> dict[str, Any]:
    """Tool arguments from the input of ``invoke``: a mapping, a tool-call dict or a scalar."""
    if isinstance(value, Mapping):
        if value.get("type") == "tool_call" and isinstance(value.get("args"), Mapping):
            return dict(value["args"])
        return dict(value)
    return {} if value is None else {"input": value}


def _call_args(tool: Any, a: tuple[Any, ...], kw: dict[str, Any]) -> dict[str, Any]:
    """Arguments of a direct call ``tool(...)``, by parameter name when the signature allows."""
    try:
        sig = inspect.signature(tool)
        bound = sig.bind(*a, **kw).arguments
    except (TypeError, ValueError):
        return _args_of(a[0]) if len(a) == 1 and not kw else {"args": list(a), **kw}
    args: dict[str, Any] = {}
    for name, value in bound.items():
        if sig.parameters[name].kind is inspect.Parameter.VAR_KEYWORD:
            args.update(value)
        elif name in ("input", "tool_input"):
            args.update(_args_of(value))
        else:
            args[name] = value
    return args


class GuardedTool:
    """A thin proxy over a tool object: ``invoke``, ``run`` and direct calls pass the gate.

    Other attributes are delegated to the original, except the ones that would run the tool
    without the gate (``batch``, ``stream``, ``func`` and similar), which raise
    ``AttributeError``.
    """

    def __init__(self, tool: Any, gate: Gate | None = None, agent: str = "default") -> None:
        name = str(tool.name)

        def to_action(a: tuple[Any, ...], kw: dict[str, Any]) -> Action:
            value = a[0] if a else kw.get("input", kw.get("tool_input"))
            return Action(tool=name, args=_args_of(value), agent=agent)

        self._tool = tool
        self._invoke: Callable[..., Any] | None = None
        self._ainvoke: Callable[..., Any] | None = None
        if callable(getattr(tool, "invoke", None)):
            self._invoke = enforce(
                lambda input, config=None, **kw: tool.invoke(input, config, **kw),
                gate=gate,
                agent=agent,
                to_action=to_action,
            )
        if callable(getattr(tool, "ainvoke", None)):

            async def _raw_ainvoke(input: Any, config: Any = None, **kw: Any) -> Any:
                return await tool.ainvoke(input, config, **kw)

            self._ainvoke = enforce(_raw_ainvoke, gate=gate, agent=agent, to_action=to_action)
        self._run: Callable[..., Any] | None = None
        self._arun: Callable[..., Any] | None = None
        if callable(getattr(tool, "run", None)):
            self._run = enforce(
                lambda *a, **kw: tool.run(*a, **kw), gate=gate, agent=agent, to_action=to_action
            )
        if callable(getattr(tool, "arun", None)):

            async def _raw_arun(*a: Any, **kw: Any) -> Any:
                return await tool.arun(*a, **kw)

            self._arun = enforce(_raw_arun, gate=gate, agent=agent, to_action=to_action)

        def _raw_call(*a: Any, **kw: Any) -> Any:
            return tool(*a, **kw)

        self._call = enforce(
            _raw_call,
            gate=gate,
            agent=agent,
            to_action=lambda a, kw: Action(tool=name, args=_call_args(tool, a, kw), agent=agent),
        )

    @property
    def __wrapped__(self) -> Any:
        return self._tool

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        """Call the wrapped tool's ``invoke`` after the gate has allowed the call.

        Raises:
            AttributeError: The wrapped tool has no ``invoke``.
        """
        if self._invoke is None:
            raise AttributeError(f"{self._tool!r} has no invoke")
        return self._invoke(input, config, **kwargs)

    async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        """Call the wrapped tool's ``ainvoke`` after the gate has allowed the call.

        Raises:
            AttributeError: The wrapped tool has no ``ainvoke``.
        """
        if self._ainvoke is None:
            raise AttributeError(f"{self._tool!r} has no ainvoke")
        return await self._ainvoke(input, config, **kwargs)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Call the wrapped tool directly, after the gate has allowed the call."""
        return self._call(*args, **kwargs)

    def __getattr__(self, item: str) -> Any:
        if item in {"_tool", "_invoke", "_ainvoke", "_run", "_arun", "_call"}:
            raise AttributeError(item)
        if item == "run" and self._run is not None:
            return self._run
        if item == "arun" and self._arun is not None:
            return self._arun
        if item in _UNGATED and hasattr(self._tool, item):
            raise AttributeError(f"{item!r} would run the tool without the gate; use invoke")
        return getattr(self._tool, item)

    def __repr__(self) -> str:
        return f"GuardedTool({self._tool!r})"


def _guard_function(
    fn: Callable[..., Any], name: str, gate: Gate | None, agent: str
) -> Callable[..., Any]:
    """Gate the plain function behind a tool under the tool's name."""

    def to_action(a: tuple[Any, ...], kw: dict[str, Any]) -> Action:
        return Action(tool=str(name), args=_call_args(fn, a, kw), agent=agent)

    return enforce(fn, gate=gate, agent=agent, to_action=to_action)


def _guard_object(tool: Any, gate: Gate | None, agent: str) -> Any:
    """Guard a tool object.

    Pydantic tools (LangChain ``BaseTool``) are shallow-copied with guarded ``invoke``,
    ``ainvoke``, ``run`` and ``arun`` so they stay real tool instances for ``ToolNode``. Their
    ``batch``, ``stream`` and direct call go through those four, and the copy's ``func`` and
    ``coroutine`` are guarded too. Anything else gets a proxy.
    """
    proxy = GuardedTool(tool, gate, agent)
    if not callable(getattr(tool, "model_copy", None)):
        return proxy
    try:
        clone = tool.model_copy()
        for attr in ("invoke", "ainvoke", "run", "arun"):
            if getattr(proxy, f"_{attr}") is not None:
                object.__setattr__(clone, attr, getattr(proxy, attr))
        # the original runs its own function, so gating the copy's never decides twice
        for attr in ("func", "coroutine"):
            fn = getattr(tool, attr, None)
            if callable(fn):
                object.__setattr__(clone, attr, _guard_function(fn, tool.name, gate, agent))
    except Exception:  # not a pydantic model we can copy: the proxy still guards calls
        logger.debug("could not copy tool %r; using a proxy", tool, exc_info=True)
        return proxy
    return clone


def guard_tools(
    tools: Sequence[Any], gate: Gate | None = None, agent: str = "default"
) -> list[Any]:
    """Wrap each tool so invoking it is checked by the gate first.

    Tool objects (``name`` plus ``invoke``/``ainvoke``) become :class:`GuardedTool`
    proxies, except pydantic tools such as LangChain's ``BaseTool``: those are copied with
    guarded ``invoke``, ``ainvoke``, ``run`` and ``arun`` so ``isinstance`` checks and
    ``ToolNode`` keep working.
    Plain callables are wrapped with ``enforce`` and keep their own name. A denied call
    raises :class:`aeon.axioms.ActionBlocked`.
    """
    guarded: list[Any] = []
    for tool in tools:
        has_object_api = hasattr(tool, "name") and (
            callable(getattr(tool, "invoke", None)) or callable(getattr(tool, "ainvoke", None))
        )
        if has_object_api:
            guarded.append(_guard_object(tool, gate, agent))
        elif callable(tool) and not inspect.isclass(tool):
            guarded.append(enforce(tool, gate=gate, agent=agent))
        else:
            raise TypeError(f"cannot guard {tool!r}: expected a tool object or a callable")
    return guarded
