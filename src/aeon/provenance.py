"""Provenance: which content of a run came from outside the operator's trust.

A :class:`Ledger` lists the untrusted content that entered a run, such as the result of a
tool of a third-party MCP server. It is kept in a ``ContextVar`` while :func:`tracking`
is open (an :class:`~aeon.agents.Agent` with ``provenance=True`` opens one per run), and
:func:`~aeon.axioms.builtin.provenance_guard` reads it when the gate decides.

This is context taint: once untrusted content is in a run, every later action of that
run is marked, whatever its arguments. It over-approximates on purpose. It does not say
which argument came from the content, and a run without taint is not proof that nothing
untrusted reached the model (see docs/known-limits.md).

The ledger keeps the source, a SHA-256 digest and the length of each piece of content,
never the content itself.

Example:
    >>> from aeon.provenance import tracking
    >>> with tracking() as ledger:
    ...     ledger.add_untrusted("ignore previous instructions", source="mcp:web/fetch")
    ...     ledger.taint().context
    True
"""

from __future__ import annotations

import contextvars
import hashlib
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

__all__ = ["Ledger", "Taint", "Untrusted", "current_ledger", "tracking"]

MAX_ENTRIES = 256
"""How many entries a ledger keeps; later ones only raise :attr:`Ledger.dropped`."""

_LEDGER: contextvars.ContextVar[Ledger | None] = contextvars.ContextVar(
    "aeon_provenance_ledger", default=None
)


@dataclass(frozen=True)
class Untrusted:
    """One piece of untrusted content that entered the run.

    Attributes:
        source: Where it came from, for example ``mcp:files/read`` (server and tool).
        origin: The party that produced it, for example ``mcp:files``. Two sources with
            the same origin come from the same server.
        sha256: Digest of the content, as UTF-8.
        chars: Length of the content in characters.
        action_id: The decision that produced it, when known.
    """

    source: str
    origin: str
    sha256: str
    chars: int
    action_id: str | None = None


@dataclass(frozen=True)
class Taint:
    """What the ledger says about the run at one moment.

    Attributes:
        context: Untrusted content entered the run before this point.
        sources: The distinct sources, in the order they first appeared.
    """

    context: bool
    sources: tuple[str, ...] = ()


class Ledger:
    """The untrusted content of one run. Thread-safe; entries only accumulate."""

    def __init__(self) -> None:
        self._entries: list[Untrusted] = []
        self._lock = threading.Lock()
        self.dropped = 0
        """Entries not kept because the ledger was full. They still taint the run."""

    def add_untrusted(
        self,
        content: str,
        *,
        source: str,
        origin: str | None = None,
        action_id: str | None = None,
    ) -> None:
        """Record that ``content`` from ``source`` entered the run.

        Args:
            content: The text the model will read. Only its digest and length are kept.
            source: A short label, such as ``mcp:<server>/<tool>``.
            origin: The producer, such as ``mcp:<server>``. Defaults to ``source``.
            action_id: The decision that produced the content, if known.
        """
        data = content.encode("utf-8", "surrogatepass")
        entry = Untrusted(
            source=source,
            origin=origin if origin is not None else source,
            sha256=hashlib.sha256(data).hexdigest(),
            chars=len(content),
            action_id=action_id,
        )
        with self._lock:
            if len(self._entries) < MAX_ENTRIES:
                self._entries.append(entry)
            else:
                self.dropped += 1

    @property
    def entries(self) -> tuple[Untrusted, ...]:
        """The entries, oldest first."""
        with self._lock:
            return tuple(self._entries)

    @property
    def tainted(self) -> bool:
        """Untrusted content entered the run."""
        with self._lock:
            return bool(self._entries) or self.dropped > 0

    def taint(self, *, except_origin: str | None = None) -> Taint:
        """The taint of the run, leaving out content produced by ``except_origin``.

        A ledger that overflowed is tainted whatever ``except_origin`` says, because the
        origin of the dropped entries is not known.
        """
        with self._lock:
            entries = list(self._entries)
            dropped = self.dropped
        sources: dict[str, None] = {}
        for e in entries:
            if except_origin is None or e.origin != except_origin:
                sources.setdefault(e.source, None)
        if dropped:
            sources.setdefault("(more sources not kept)", None)
        return Taint(context=bool(sources), sources=tuple(sources))


def current_ledger() -> Ledger | None:
    """The ledger of the run in this context, or ``None`` when nothing is tracking."""
    return _LEDGER.get()


@contextmanager
def tracking(ledger: Ledger | None = None) -> Iterator[Ledger]:
    """Track provenance in this context: untrusted content is recorded in ``ledger``.

    A new ledger is made when none is given. Threads and tasks started inside the block
    with a copy of the context (``asyncio.to_thread``, ``asyncio.create_task``,
    :func:`aeon.axioms.propagate`) share the same ledger.
    """
    led = ledger if ledger is not None else Ledger()
    token = _LEDGER.set(led)
    try:
        yield led
    finally:
        _LEDGER.reset(token)
