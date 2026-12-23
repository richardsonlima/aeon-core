"""Provenance: which content of a run came from outside the operator's trust.

A :class:`Ledger` lists the untrusted content that entered a run, such as the result of a
tool of a third-party MCP server. It is kept in a ``ContextVar`` while :func:`tracking`
is open (an :class:`~aeon.agents.Agent` with ``provenance=True`` opens one per run), and
:func:`~aeon.axioms.builtin.provenance_guard` reads it when the gate decides.

This is context taint: once untrusted content is in a run, every later action of that
run is marked, whatever its arguments. It over-approximates on purpose, and a run without
taint is not proof that nothing untrusted reached the model (see docs/known-limits.md).

:meth:`Ledger.match` adds value taint: which arguments of a call repeat a piece of that
content, such as an address, a path or an identifier. It is a comparison of text, so a
value the model rewrote, encoded or translated is not found.

The ledger keeps the source, a SHA-256 digest and the length of each piece of content,
never the content itself. To compare values it also keeps digests of the pieces, keyed
with random bytes that live and end with the ledger.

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
import secrets
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from aeon._fragments import argument_fragments, content_fragments
from aeon.axioms._origin import running

__all__ = ["Ledger", "Taint", "Untrusted", "current_ledger", "tracking"]

MAX_ENTRIES = 256
"""How many entries a ledger keeps; later ones only raise :attr:`Ledger.dropped`."""

MAX_FRAGMENTS = 65_536
"""How many distinct pieces a ledger can compare against. Past that, :meth:`Ledger.match`
marks every argument it cannot clear."""

MAX_ARGUMENT_FRAGMENTS = 16_384
"""An argument with more pieces than this is marked without being compared."""

_NOT_KEPT = "(more sources not kept)"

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
        sources: The distinct sources, in the order they first appeared. From
            :meth:`Ledger.match`, only the sources of the content that ``args`` repeat.
        args: The names of the arguments that repeat a piece of untrusted content. Always
            empty from :meth:`Ledger.taint`, which does not look at arguments.
    """

    context: bool
    sources: tuple[str, ...] = ()
    args: tuple[str, ...] = ()


class Ledger:
    """The untrusted content of one run. Thread-safe; entries only accumulate."""

    def __init__(self) -> None:
        self._entries: list[Untrusted] = []
        self._lock = threading.Lock()
        self.dropped = 0
        """Entries not kept because the ledger was full. They still taint the run."""
        self._key = secrets.token_bytes(32)
        self._fragments: dict[bytes, set[tuple[str, str | None]]] = {}
        self._trusted: set[bytes] = set()
        self._partial = False  # some piece of untrusted content could not be kept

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
            content: The text the model will read. Only its digest and length are kept,
                and keyed digests of its pieces for :meth:`match`.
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
        label: tuple[str, str | None] = (entry.source, entry.origin)
        with self._lock:  # the entry first: the run is tainted whatever the pieces are
            if len(self._entries) < MAX_ENTRIES:
                self._entries.append(entry)
            else:
                self.dropped += 1
                label = (_NOT_KEPT, None)
        pieces, whole = self._digests(content_fragments(content), MAX_FRAGMENTS)
        with self._lock:
            self._partial = self._partial or not whole
            for piece in pieces:
                known = self._fragments.get(piece)
                if known is not None:
                    known.add(label)
                elif len(self._fragments) < MAX_FRAGMENTS:
                    self._fragments[piece] = {label}
                else:
                    self._partial = True

    def add_trusted(self, text: str) -> None:
        """Do not count the pieces of ``text`` as untrusted, wherever else they appear.

        For text the operator or the user wrote, such as the prompt: an address the user
        typed is the user's, even when a ticket repeats it. Never pass text a model wrote:
        it may carry what the content told the model to do. An agent that tracks
        provenance records its instructions and the user messages of a run, except when
        the run was started by another agent's tool or by a later step of a workflow. It
        changes :meth:`match` only, never :meth:`taint`, and lasts as long as the ledger.
        """
        pieces, _ = self._digests(content_fragments(text), MAX_FRAGMENTS)
        with self._lock:
            for piece in pieces:
                if len(self._trusted) >= MAX_FRAGMENTS:
                    break  # fewer trusted pieces only means more matches
                self._trusted.add(piece)

    def _digests(self, fragments: Iterable[str], limit: int) -> tuple[list[bytes], bool]:
        """Distinct keyed digests of ``fragments``, and whether that is all of them."""
        out: dict[bytes, None] = {}
        try:
            for fragment in fragments:
                data = fragment.encode("utf-8", "surrogatepass")
                piece = hashlib.blake2b(data, key=self._key, digest_size=16).digest()
                if piece not in out:
                    if len(out) >= limit:
                        return list(out), False
                    out[piece] = None
        except (OverflowError, ValueError):  # too many values, or too long a number
            return list(out), False
        return list(out), True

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
            sources.setdefault(_NOT_KEPT, None)
        return Taint(context=bool(sources), sources=tuple(sources))

    def match(self, args: Mapping[str, Any], *, except_origin: str | None = None) -> Taint:
        """Which of ``args`` repeat a piece of the untrusted content.

        The comparison ignores case, compatibility forms and invisible characters. A piece
        is a whole value or line, or a distinctive part of it: an address, a URL or its
        host, a path, an identifier, a hyphenated word, a long number. Nested values count
        for the argument that holds them. A plain word counts only when it is the whole
        value.

        Text that was paraphrased, encoded, translated or split is not found, so an empty
        ``args`` does not mean the arguments are the user's own. When the ledger could not
        keep every piece, or an argument is too large, the argument is marked.

        Args:
            args: The arguments of the call.
            except_origin: Leave out content produced by this origin, as in :meth:`taint`.
        """
        context = self.taint(except_origin=except_origin).context
        if not context:
            return Taint(context=False)
        marked: list[str] = []
        sources: dict[str, None] = {}
        for name, value in args.items():
            pieces, whole = self._digests(argument_fragments(value), MAX_ARGUMENT_FRAGMENTS)
            found = self._sources_of(pieces, except_origin)
            if not whole:
                found.setdefault("(too large to compare)", None)
            if found:
                marked.append(str(name))
                sources.update(found)
        return Taint(context=True, sources=tuple(sources), args=tuple(marked))

    def _sources_of(self, pieces: list[bytes], except_origin: str | None) -> dict[str, None]:
        found: dict[str, None] = {}
        with self._lock:
            for piece in pieces:
                if piece in self._trusted:
                    continue
                labels = self._fragments.get(piece)
                if labels is None:
                    if self._partial:  # it may be one of the pieces that did not fit
                        found.setdefault(_NOT_KEPT, None)
                    continue
                for source, origin in sorted(labels, key=str):
                    if except_origin is None or origin != except_origin:
                        found.setdefault(source, None)
        return found


_MODEL_PROMPT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "aeon_model_prompt", default=False
)


@contextmanager
def _model_prompt(written: bool = True) -> Iterator[None]:
    """Runs started inside take a prompt a model wrote, so it is not trusted text."""
    token = _MODEL_PROMPT.set(written or _MODEL_PROMPT.get())
    try:
        yield
    finally:
        _MODEL_PROMPT.reset(token)


def _prompt_is_the_users() -> bool:
    """Whether a run starting here has its prompt from the user, not from a model.

    A run started while a gated tool runs (a delegation, an agent used as a tool) gets
    its prompt from the model that called the tool.
    """
    return not _MODEL_PROMPT.get() and running() is None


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
