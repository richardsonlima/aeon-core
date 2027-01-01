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
        "stream_events",
        # these return another runnable, or a copy, built around the original
        "as_tool",
        "assign",
        "bind",
        "configurable_alternatives",
        "configurable_fields",
        "copy",
        "map",
        "model_copy",
        "pick",
        "pipe",
        "with_alisteners",
        "with_config",
        "with_fallbacks",
        "with_listeners",
        "with_retry",
        "with_types",
    }
)


# Options of LangChain's ``BaseTool.run`` that never reach the tool's own function.
_RUN_OPTIONS = frozenset(
    {
        "verbose",
        "start_color",
        "color",
        "callbacks",
        "tags",
        "metadata",
        "run_name",
        "run_id",
        "config",
        "tool_call_id",
    }
)


def _is_langchain_tool(tool: Any) -> bool:
    """Whether ``tool`` is a real ``BaseTool``, told by its class names, with no import."""
    return any(
        c.__name__ == "BaseTool" and c.__module__.startswith("langchain_core.")
        for c in type(tool).__mro__
    )


def _declared(tool: Any) -> list[str]:
    """Parameter names a tool object declares, in order; empty when it declares none."""
    schema = getattr(tool, "args_schema", None)
    fields = getattr(schema, "model_fields", None) or getattr(schema, "__fields__", None)
    if not isinstance(fields, Mapping) or not fields:
        fields = getattr(tool, "args", None)
    return [str(n) for n in fields] if isinstance(fields, Mapping) else []


def _aliases(field: Any) -> list[Any]:
    """The aliases a schema field is read from, in order: names, or paths into nested values."""
    alias = getattr(field, "validation_alias", None) or getattr(field, "alias", None)
    choices = getattr(alias, "choices", None) or (alias,)  # several aliases, or one
    return [path for c in choices if (path := getattr(c, "path", c))]


def _at(args: Mapping[str, Any], path: Any) -> tuple[Any, ...]:
    """The value of ``args`` at ``path``, in a tuple; empty when there is none."""
    value: Any = args
    for step in (path,) if isinstance(path, str) else path:
        if isinstance(value, (str, bytes)):  # the schema library does not index into text
            return ()
        try:
            value = value[step]
        except (KeyError, IndexError, TypeError):
            return ()
    return (value,)


class _ByName(dict[str, Any]):
    """Arguments under their parameters' own names; ``sent`` has them as the caller sent them."""

    sent: dict[str, Any]  # read by ``schema_check``, since the schema names the aliases


def _named(tool: Any, args: dict[str, Any]) -> dict[str, Any]:
    """``args`` with each value sent under an alias also under its parameter's own name.

    The tool accepts the alias and runs with the parameter, which is the name rules are
    written against. When a call has both, the name gets the value the tool will use, in
    the order the schema library reads them: the aliases first, then the name.
    """
    schema = getattr(tool, "args_schema", None)
    fields = getattr(schema, "model_fields", None) or getattr(schema, "__fields__", None)
    config = getattr(schema, "model_config", None)
    ignored = isinstance(config, Mapping) and config.get("validate_by_alias") is False
    if ignored or not isinstance(fields, Mapping):
        return args
    named = _ByName(args)
    named.sent = args
    for name, field in fields.items():
        found = next((v for path in _aliases(field) if (v := _at(args, path))), ())
        if found:
            named[name] = found[0]
    return named if named != args else args


def _scalar_args(tool: Any, value: Any) -> dict[str, Any]:
    """Arguments for a bare value, which a tool with a schema binds to its first parameter.

    The value also stays under ``input``, unless the tool declares another parameter with
    that name, so rules written against ``input`` keep working.
    """
    names = _declared(tool)
    if not names:
        return {"input": value}
    args = {names[0]: value}
    if "input" not in names:
        args["input"] = value
    return args


def _args_of(tool: Any, value: Any) -> dict[str, Any]:
    """Tool arguments from the single input of a tool object: a mapping or a bare value."""
    if isinstance(value, Mapping):
        return _named(tool, dict(value))
    return {} if value is None else _scalar_args(tool, value)


def _invoke_args(tool: Any, a: tuple[Any, ...], kw: dict[str, Any]) -> dict[str, Any]:
    """Arguments of ``invoke`` / ``ainvoke``, the only calls that unwrap a tool-call dict."""
    value = a[0] if a else kw.get("input")
    if (
        isinstance(value, Mapping)
        and value.get("type") == "tool_call"
        and isinstance(value.get("args"), Mapping)
    ):
        value = value["args"]
    extra = {k: v for k, v in kw.items() if k not in ("input", "config")}
    return _merge(_args_of(tool, value), extra)


def _merge(args: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Join both, keeping ``args`` nested under ``input`` when a name appears twice."""
    if not extra:
        return args
    return {"input": args, **extra} if args.keys() & extra.keys() else {**args, **extra}


def _bound_args(fn: Any, a: tuple[Any, ...], kw: dict[str, Any]) -> dict[str, Any]:
    """Arguments of the call ``fn(...)`` by parameter name, when the signature allows."""
    try:
        sig = inspect.signature(fn)
        bound = sig.bind(*a, **kw).arguments
    except (TypeError, ValueError):
        return {"args": list(a), **kw}
    args: dict[str, Any] = {}
    for name, value in bound.items():
        var_keyword = sig.parameters[name].kind is inspect.Parameter.VAR_KEYWORD
        # an extra key can repeat a positional-only name; it must not replace the real value
        if var_keyword and not (args.keys() & value.keys()):
            args.update(value)
        else:
            args[name] = value
    return args


def _call_args(
    tool: Any, fn: Any, a: tuple[Any, ...], kw: dict[str, Any], *, is_run: bool
) -> dict[str, Any]:
    """Arguments of ``tool.run(...)`` or ``tool(...)``.

    The first parameter of ``run`` is the tool's whole input, whatever its name, unless the
    tool declares an argument with that name. A direct call follows its own signature, except
    for a parameter named ``input`` / ``tool_input`` or a mapping passed on its own.
    """
    args = _bound_args(fn, a, kw)
    if _is_langchain_tool(tool):
        args = {k: v for k, v in args.items() if k not in _RUN_OPTIONS}
    try:
        param = next(iter(inspect.signature(fn).parameters.values()), None)
    except (TypeError, ValueError):
        return args
    if param is None or param.kind is inspect.Parameter.VAR_KEYWORD or param.name not in args:
        return args
    first, value = param.name, args[param.name]
    if param.kind is inspect.Parameter.VAR_POSITIONAL:
        if len(value) != 1:
            return args
        value = value[0]
    declared = _declared(tool)
    whole = first in ("tool_input", "input")
    if not whole and first not in declared:
        by_mapping = isinstance(value, Mapping) and (is_run or len(args) == 1)
        whole = by_mapping or (is_run and bool(declared))
    if whole:
        del args[first]
        return _merge(_args_of(tool, value), args)
    return args


class GuardedTool:
    """A thin proxy over a tool object: ``invoke``, ``run`` and direct calls pass the gate.

    Other attributes are delegated to the original, except the ones that would run the tool
    without the gate (``batch``, ``stream``, ``func`` and similar) or build another runnable
    around it (``bind``, ``with_retry``, ``pipe`` and similar), which raise ``AttributeError``.
    """

    def __init__(self, tool: Any, gate: Gate | None = None, agent: str = "default") -> None:
        name = str(tool.name)

        def to_action(a: tuple[Any, ...], kw: dict[str, Any]) -> Action:
            return Action(tool=name, args=_invoke_args(tool, a, kw), agent=agent)

        def calling(
            fn: Any, *, is_run: bool
        ) -> Callable[[tuple[Any, ...], dict[str, Any]], Action]:
            return lambda a, kw: Action(
                tool=name, args=_call_args(tool, fn, a, kw, is_run=is_run), agent=agent
            )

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
                lambda *a, **kw: tool.run(*a, **kw),
                gate=gate,
                agent=agent,
                to_action=calling(tool.run, is_run=True),
            )
        if callable(getattr(tool, "arun", None)):

            async def _raw_arun(*a: Any, **kw: Any) -> Any:
                return await tool.arun(*a, **kw)

            self._arun = enforce(
                _raw_arun, gate=gate, agent=agent, to_action=calling(tool.arun, is_run=True)
            )

        def _raw_call(*a: Any, **kw: Any) -> Any:
            return tool(*a, **kw)

        self._call = enforce(
            _raw_call, gate=gate, agent=agent, to_action=calling(tool, is_run=False)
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
            raise AttributeError(
                f"{item!r} would run the tool without the gate; use invoke, or guard the result"
            )
        return getattr(self._tool, item)

    def __repr__(self) -> str:
        return f"GuardedTool({self._tool!r})"


def _guard_function(
    fn: Callable[..., Any], name: str, gate: Gate | None, agent: str
) -> Callable[..., Any]:
    """Gate a plain function as the tool ``name``, whatever its parameters are called."""

    def to_action(a: tuple[Any, ...], kw: dict[str, Any]) -> Action:
        return Action(tool=str(name), args=_bound_args(fn, a, kw), agent=agent)

    return enforce(fn, gate=gate, agent=agent, to_action=to_action)


def _guard_object(tool: Any, gate: Gate | None, agent: str) -> Any:
    """Guard a tool object.

    LangChain tools (``BaseTool``) are shallow-copied with guarded ``invoke``,
    ``ainvoke``, ``run`` and ``arun`` so they stay real tool instances for ``ToolNode``. Their
    ``batch``, ``stream`` and direct call go through those four, and the copy's ``func`` and
    ``coroutine`` are guarded too. Anything else gets a proxy, pydantic or not: nothing says
    how its other methods run it.
    """
    proxy = GuardedTool(tool, gate, agent)
    if not _is_langchain_tool(tool):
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
    except Exception:  # a tool we cannot copy: the proxy still guards calls
        logger.debug("could not copy tool %r; using a proxy", tool, exc_info=True)
        return proxy
    return clone


def guard_tools(
    tools: Sequence[Any], gate: Gate | None = None, agent: str = "default"
) -> list[Any]:
    """Wrap each tool so invoking it is checked by the gate first.

    Tool objects (``name`` plus ``invoke``/``ainvoke``) become :class:`GuardedTool`
    proxies, except LangChain's ``BaseTool``: those are copied with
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
            name = getattr(tool, "__name__", "tool")
            guarded.append(_guard_function(tool, name, gate, agent))
        else:
            raise TypeError(f"cannot guard {tool!r}: expected a tool object or a callable")
    return guarded
