"""Plain Python tools behind the gate."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Mapping
from typing import Any, TypeVar

from aeon.adapters._common import as_text, blocked_message, takes_session_state
from aeon.axioms import Action, ActionBlocked, Gate, enforce

F = TypeVar("F", bound=Callable[..., Any])


class ToolBox:
    """A registry of Python tools. Every call goes through the gate first.

    >>> box = ToolBox(gate=my_gate)
    >>> @box.tool
    ... def read_file(path: str) -> str: ...
    >>> box.call("read_file", {"path": "notes.txt"})
    """

    def __init__(self, gate: Gate | None = None, agent: str = "default") -> None:
        self.gate = gate
        self.agent = agent
        self._tools: dict[str, Callable[..., Any]] = {}

        def plain(a: tuple[Any, ...], kw: dict[str, Any]) -> Action:
            return self._action(a, agent, approved=False)

        def approved(a: tuple[Any, ...], kw: dict[str, Any]) -> Action:
            return self._action(a, agent, approved=True)

        self._run = enforce(self._execute, gate=gate, to_action=plain)
        self._arun = enforce(self._aexecute, gate=gate, to_action=plain)

        # a call a human approved: the gate still decides, but a LIMIT verdict passes
        self._run_approved = enforce(self._execute, gate=gate, to_action=approved)
        self._arun_approved = enforce(self._aexecute, gate=gate, to_action=approved)

    def _action(self, a: tuple[Any, ...], agent: str, *, approved: bool) -> Action:
        """The action for ``(tool, args)``; a tool may declare its trust boundary.

        A function with a ``_aeon_boundary`` attribute (set by :class:`aeon.mcp.GatedMcp`)
        is decided with that boundary, so the caller's decision on an MCP tool is recorded
        as crossing it, with the context in its ``_aeon_context`` (the server's label).
        Other functions keep the default, ``"local"``.
        """
        tool, raw = str(a[0]), a[1]
        args = dict(raw) if isinstance(raw, Mapping) else {"value": raw}
        fn = self._tools.get(tool)
        boundary = getattr(fn, "_aeon_boundary", None)
        if isinstance(boundary, str) and boundary:
            extra = getattr(fn, "_aeon_context", None)
            context = {str(k): v for k, v in extra.items()} if isinstance(extra, dict) else {}
            return Action(
                tool=tool,
                args=args,
                agent=agent,
                approved=approved,
                boundary=boundary,
                context=context,
            )
        return Action(tool=tool, args=args, agent=agent, approved=approved)

    # -- registry ----------------------------------------------------------------------

    def tool(self, fn: F) -> F:
        """Register ``fn`` under its own name. Usable as a decorator."""
        self.add(fn.__name__, fn)
        return fn

    def add(self, name: str, fn: Callable[..., Any]) -> None:
        """Register ``fn`` under ``name``, replacing any earlier tool of that name."""
        self._tools[name] = fn

    @property
    def tools(self) -> Mapping[str, Callable[..., Any]]:
        """Return a copy of the registered tools by name."""
        return dict(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def _lookup(self, name: str) -> Callable[..., Any]:
        try:
            return self._tools[name]
        except KeyError:
            known = ", ".join(sorted(self._tools)) or "none"
            raise KeyError(f"unknown tool {name!r}; registered tools: {known}") from None

    def _execute(
        self, tool: str, args: Mapping[str, Any], session_state: dict[str, Any] | None = None
    ) -> Any:
        fn = self._lookup(tool)
        return fn(**_with_state(tool, fn, args, session_state))

    async def _aexecute(
        self, tool: str, args: Mapping[str, Any], session_state: dict[str, Any] | None = None
    ) -> Any:
        fn = self._lookup(tool)
        kwargs = _with_state(tool, fn, args, session_state)
        result = getattr(fn, "aeon_async", fn)(**kwargs)
        return await result if inspect.isawaitable(result) else result

    # -- calling -----------------------------------------------------------------------

    def call(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        *,
        approved: bool = False,
        session_state: dict[str, Any] | None = None,
    ) -> Any:
        """Run a tool through the gate. A denied call raises :class:`ActionBlocked`.

        ``approved=True`` marks the action as approved by a human. The gate still decides
        and records it (``approved`` in the decision record); rules that honour approval,
        such as ``require_approval`` and ``deny_tools`` with ``unless_approved``, let it
        pass, and any other BLOCK still blocks. Pass it only for a call a human approved.

        A tool that names a ``session_state`` parameter gets ``session_state`` (a new
        empty dict when it is None). It is passed after the gate decided on ``args``, so
        it is not part of the action; ``session_state`` in ``args`` is refused.

        An async tool is run to completion when no event loop is running; inside one,
        use :meth:`acall`.

        Raises:
            RuntimeError: An async tool called from inside a running event loop.
            TypeError: ``args`` contains ``session_state`` (raised after the gate's
                decision, so the attempt is in the audit log).
        """
        fn = self._lookup(name)
        if inspect.iscoroutinefunction(fn):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return asyncio.run(
                    self.acall(name, args, approved=approved, session_state=session_state)
                )
            raise RuntimeError(f"tool {name!r} is async; use acall() inside an event loop")
        run = self._run_approved if approved else self._run
        return run(name, dict(args or {}), session_state=session_state)

    async def acall(
        self,
        name: str,
        args: Mapping[str, Any] | None = None,
        *,
        approved: bool = False,
        session_state: dict[str, Any] | None = None,
    ) -> Any:
        """Async variant of :meth:`call`. Sync tools are called directly, async ones awaited."""
        self._lookup(name)
        run = self._arun_approved if approved else self._arun
        return await run(name, dict(args or {}), session_state=session_state)

    def as_executor(self) -> Callable[[str, Mapping[str, Any]], Any]:
        """``(tool, args) -> result``, for code that already takes an executor."""
        return self.call

    def safe_call(self, name: str, args: Mapping[str, Any] | None = None) -> str:
        """Like :meth:`call` but returns text for the model instead of raising."""
        return self.run_text(name, args)[0]

    def run_text(
        self, name: str, args: Mapping[str, Any] | None = None, *, approved: bool = False
    ) -> tuple[str, bool]:
        """Run a tool and return ``(text, is_error)``. Never raises for tool or gate errors."""
        try:
            return as_text(self.call(name, args, approved=approved)), False
        except ActionBlocked as exc:
            return blocked_message(exc), True
        except KeyError as exc:
            return f"Error: {exc.args[0]}", True
        except Exception as exc:
            return f"Error: {type(exc).__name__}: {exc}", True


def _with_state(
    tool: str, fn: Callable[..., Any], args: Mapping[str, Any], state: dict[str, Any] | None
) -> dict[str, Any]:
    if "session_state" in args:
        raise TypeError(f"tool {tool!r}: session_state is filled in by the agent, not passed")
    if not takes_session_state(fn):
        return dict(args)
    return {**args, "session_state": state if state is not None else {}}
