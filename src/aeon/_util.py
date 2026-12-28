"""Small helpers shared by the decision and observation paths. Stdlib only."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
import uuid
from collections.abc import Iterator, Mapping
from typing import Any


def canonical_json(obj: Any) -> str:
    """Deterministic JSON: sorted keys, no whitespace, non-JSON values stringified."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest(obj: Any) -> str:
    """sha256 of the canonical JSON form of ``obj``.

    Values that cannot be serialised canonically (mixed-type keys, cycles) fall back to a
    digest of their ``repr``, and those without a usable ``repr`` (nested too deep, an
    integer too long to print) to a digest of ``describe``. Hashing never raises on the
    decision path: a call whose arguments cannot be hashed would not be in the audit log.
    """
    try:
        return sha256_hex(canonical_json(obj))
    except Exception:
        with contextlib.suppress(Exception):
            return sha256_hex("repr:" + repr(obj))
    sha = hashlib.sha256(b"describe:")
    for piece in describe(obj):
        sha.update(piece.encode("utf-8", "backslashreplace"))
    return sha.hexdigest()


_PRINTABLE_BITS = 14_000
"""Longer integers may be over the interpreter's limit of 4300 digits for ``str``."""


def describe(obj: Any) -> Iterator[str]:
    """Yield a text form of ``obj`` in pieces. It has no depth limit and never raises.

    For values that ``repr`` refuses. A container inside itself is written as ``<cycle>``,
    and a value whose ``repr`` raises as the name of its type.
    """
    done = object()  # marks where a container ends, so the path to the root stays known
    stack: list[tuple[object, Any]] = [(None, obj)]
    path: set[int] = set()
    while stack:
        mark, item = stack.pop()
        if mark is done:
            path.discard(id(item))
            yield ")"
        elif isinstance(item, dict | list | tuple | set | frozenset):
            if id(item) in path:
                yield "<cycle>,"
                continue
            try:
                parts = list(item.items() if isinstance(item, dict) else item)
            except Exception:
                parts = []
            path.add(id(item))
            yield f"{type(item).__name__}("
            stack.append((done, item))  # the item itself: a freed one could give up its id
            stack.extend((None, part) for part in reversed(parts))
        elif isinstance(item, int) and item.bit_length() > _PRINTABLE_BITS:
            yield f"{int(item):#x},"
        else:
            try:
                yield f"{item!r},"
            except Exception:
                yield f"<{type(item).__name__}>,"


def new_id() -> str:
    return uuid.uuid4().hex


def utc_now_iso() -> str:
    """Wall-clock UTC timestamp with millisecond precision. Used for display, never for ordering."""
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int((t % 1) * 1000):03d}Z"


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def freeze(mapping: Mapping[str, Any] | None) -> dict[str, Any]:
    return dict(mapping) if mapping else {}


def csv_safe(value: Any) -> Any:
    """Neutralise spreadsheet formulas in exported text cells (``=``, ``+``, ``-``, ``@``)."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def text_of(value: Any, limit: int = 2000) -> str:
    """Return the start of the text form of a value. Never raises."""
    if isinstance(value, str):
        return value[:limit]
    try:
        return repr(value)[:limit]
    except Exception:
        text, pieces = "", describe(value)
        while len(text) < limit and (piece := next(pieces, None)) is not None:
            text += piece
        return text[:limit]
