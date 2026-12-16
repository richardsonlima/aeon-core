"""Delegation chain: which decision led to each action, carried in a ``ContextVar``.

While an executor wrapped by :func:`aeon.axioms.enforce` runs, the action it runs and the
decision that allowed it are the *running* action of the context. Every action decided
inside it, by any gate, gets an :class:`~aeon.axioms.Origin` that points back to that
decision, so the audit log can rebuild the chain from any decision to its root.

Like the delegated scope, the chain follows the context: ``asyncio`` tasks and
``asyncio.to_thread`` copy it, a bare ``threading.Thread`` or an executor pool does not
(wrap the callable with :func:`propagate`). An action decided outside the context shows
up as a root.
"""

from __future__ import annotations

import contextvars
import functools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, TypeVar

from aeon.axioms import _scope
from aeon.axioms._types import Action, Hop, Origin

__all__ = ["MAX_CHAIN", "propagate"]

MAX_CHAIN = 16
"""The most hops kept in ``Origin.chain``; ``Origin.depth`` still counts them all."""

R = TypeVar("R")

_RUNNING: contextvars.ContextVar[tuple[Action, str] | None] = contextvars.ContextVar(
    "aeon_running_action", default=None
)


def running() -> tuple[Action, str] | None:
    """The action running in this context and the id of the decision that allowed it."""
    return _RUNNING.get()


@contextmanager
def running_as(action: Action, decision_id: str) -> Iterator[None]:
    """Mark ``action`` as running for the block: actions decided inside descend from it."""
    previous = _RUNNING.get()
    token = _RUNNING.set((action, decision_id))
    try:
        yield
    finally:
        try:
            _RUNNING.reset(token)
        except ValueError:  # closed in another context (a generator): restore what was there
            _RUNNING.set(previous)


def _child_origin(parent: Action, parent_decision: str) -> Origin:
    base = parent.origin or Origin(parent.agent)
    hops = (*base.chain, Hop(parent.agent, parent_decision, parent.tool))[-MAX_CHAIN:]
    return Origin(
        originator=base.originator,
        chain=hops,
        chain_id=base.chain_id or parent_decision,
        principal=base.principal,
        depth=(base.depth or 0) + 1,
        declared=base.declared,
    )


def _same_call_origin(parent: Action, parent_decision: str) -> Origin:
    """The origin of a second gate on the same call: the outer one, tied to its chain."""
    base = parent.origin
    if base is None:
        return Origin(parent.agent, chain_id=parent_decision)
    if base.chain_id is not None:
        return base
    return replace(base, chain_id=parent_decision)


def resolve(action: Action) -> Action:
    """``action`` with its origin and boundary filled in from the context.

    An origin set by the caller is kept. A root action (nothing running, no scope open)
    is returned as is: ``origin=None`` means it starts its own chain. Two gates deciding
    the same agent and tool in a row (a tool box over a function that is also wrapped)
    add no hop: the inner action gets the origin of the outer one and its chain id. An
    action inside a delegated scope crosses the ``subagent`` boundary unless it names
    another one.
    """
    origin = action.origin
    if origin is None:
        current = _RUNNING.get()
        if current is not None:
            parent, parent_decision = current
            if parent.agent == action.agent and parent.tool == action.tool:
                origin = _same_call_origin(parent, parent_decision)
            else:
                origin = _child_origin(parent, parent_decision)
    boundary = action.boundary
    if boundary == "local" and _scope.active_frames():
        boundary = "subagent"
    if origin is action.origin and boundary == action.boundary:
        return action
    return replace(action, origin=origin, boundary=boundary)


def propagate(fn: Callable[..., R]) -> Callable[..., R]:
    """Carry the current delegation chain and scopes into ``fn`` wherever it runs.

    Use it when a tool hands work to a thread the context does not reach:
    ``pool.submit(propagate(work))``, ``loop.run_in_executor(None, propagate(work))`` or
    ``threading.Thread(target=propagate(work))``. Each call runs in a fresh copy of the
    context captured here, so calls can run at the same time.
    """
    captured = contextvars.copy_context()

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> R:
        return captured.copy().run(fn, *args, **kwargs)

    return run
