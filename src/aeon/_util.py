"""Small helpers shared by the decision and observation paths. Stdlib only."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
import unicodedata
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


_BIDI = {chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200E, 0x200F)}


def show_text(text: str) -> str:
    """``text`` with every invisible, control or direction character shown as ``<U+XXXX>``.

    A description that hides instructions from a human reviewer in such characters shows
    them here. Newlines and tabs are kept.
    """
    if text.isprintable():
        return text
    out = []
    for ch in text:
        if ch in "\n\t":
            out.append(ch)
        elif ch in _BIDI or unicodedata.category(ch) in ("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp"):
            out.append(f"<U+{ord(ch):04X}>")
        else:
            out.append(ch)
    return "".join(out)


def show_line(value: Any) -> str:
    """``value`` as ``show_text`` on one line, so that a name cannot pass for another line."""
    return show_text(str(value)).replace("\n", "<U+000A>").replace("\t", "<U+0009>")


def show_answer(text: str) -> str:
    """A model's answer for a terminal: only control codes are shown as ``<U+XXXX>``.

    Joiners and direction marks stay, since emoji and several scripts need them.
    """
    text = text.replace("\r\n", "\n")
    if text.isprintable():
        return text
    return "".join(
        f"<U+{ord(ch):04X}>"
        if ch not in "\n\t" and unicodedata.category(ch) in ("Cc", "Cs")
        else ch
        for ch in text
    )


def show_call(name: Any, args: Any) -> str:
    """A tool call on one line, for a person to read or approve."""
    try:
        text = json.dumps(args, ensure_ascii=False, default=str)
    except Exception:  # a prompt with odd arguments is better than none
        text = text_of(args) + " [no JSON form, may be cut]"
    return f"{show_line(name)}({show_line(text)})"


def pretty_json(obj: Any) -> str:
    """``obj`` as indented JSON, or on one line when it nests too deep to indent."""
    try:
        return json.dumps(obj, indent=2, ensure_ascii=False, default=str)
    except RecursionError:  # indenting recurses in Python; the compact form does not
        return json.dumps(obj, ensure_ascii=False, default=str)
