"""Split text into the pieces that value taint compares (see :mod:`aeon.provenance`).

Two views of the same split. :func:`content_fragments` lists every piece of untrusted text
that could later be recognised. :func:`argument_fragments` lists the pieces of one
argument that count as evidence: the whole value, its lines, and inside longer text only
the distinctive pieces (an address, a path, an identifier), so that an ordinary word both
texts happen to use does not count.

Standard library only, and linear in the length of the text: no backtracking patterns.
"""

from __future__ import annotations

import html
import os
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from decimal import Decimal
from typing import Any

__all__ = ["argument_fragments", "content_fragments"]

MAX_NODES = 10_000
"""How many values inside one argument are visited; past that it counts as too large."""

_MIN_WORD = 8  # letters only: shorter words are too common
_MIN_DIGITS = 4  # digits only, when they are the whole value
_MIN_DIGITS_INSIDE = 5  # digits only, inside longer text (a year is not evidence)
_MIN_MIXED = 7  # letters with digits or symbols, such as "evil.sh"

_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|([\\/nrtbf\"]))")
_SPLIT = re.compile(r"[\s,;<>\"'`()\[\]{}|=?&#\\]+")
_SPLIT_MORE = re.compile(r"[*!~^%]+")  # marks that also occur inside a value
_INVISIBLE = re.compile("[\\u034f\\u115f\\u1160\\ufe00-\\ufe0f\\U000e0100-\\U000e01ef]+")
_SURROGATE = re.compile("[\\ud800-\\udfff]")
_QUOTED = re.compile(r"\"([^\"\n]{1,512})\"")
_SINGLE = re.compile(r"(?<!\w)'([^'\n]{1,512})'(?!\w)")
_THOUSANDS = re.compile(r"(?<![\d,.])\d{1,3}(?:,\d{3})+(?![\d,])")
_EDGE = ".:!?*_-/~$+ \t"
_MAX_EXPANSION = 3  # a compatibility form longer than this is a symbol, not text


def _before(char: str) -> str:
    """One character ahead of NFKC: some symbols expand into a whole phrase."""
    return char if len(unicodedata.normalize("NFKC", char)) <= _MAX_EXPANSION else " "


def _after(char: str) -> str:
    """One character after NFKC: invisible ones go, typographic marks become separators."""
    category = unicodedata.category(char)
    if category == "Cf":
        return ""
    if char in "\u2018\u2019\u201a\u201b":
        return "'"
    if category in ("Pi", "Pf", "Ps", "Pe"):
        return '"'
    return " " if category[0] in "PS" else char


def _map(text: str, rule: Callable[[str], str]) -> str:
    return text.translate({ord(c): rule(c) for c in set(text) if not c.isascii()})


def _normal(text: str) -> str:
    """NFKC, no invisible characters, plain quotes and separators, case folded."""
    if text.isascii():
        return text.lower()
    text = unicodedata.normalize("NFKC", _map(text, _before))
    return _map(_INVISIBLE.sub("", text), _after).casefold()


def _unescape(match: re.Match[str]) -> str:
    if match[1]:
        return chr(int(match[1], 16))
    return match[2] if match[2] in "\\/" else "\n"  # an escaped quote ends a piece, too


def _views(text: str) -> Iterator[str]:
    """The text as it is, and as it reads once JSON escapes and HTML entities are gone."""
    yield _normal(text)
    for _ in range(2):  # JSON text is often a string inside another JSON text
        if "\\" not in text and "&" not in text:
            return
        decoded = html.unescape(_ESCAPE.sub(_unescape, text))
        if _SURROGATE.search(decoded):  # join the halves of an escaped pair
            decoded = decoded.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        if decoded == text:
            return
        yield _normal(decoded)
        text = decoded


def _atoms(text: str) -> Iterator[str]:
    """The pieces between separators, with the parts of an address or URL on their own."""
    for raw in _SPLIT.split(text):
        atom = raw.strip(_EDGE)
        if not atom:
            continue
        yield atom
        more = _SPLIT_MORE.split(atom)
        if len(more) > 1:
            yield from (p for p in (m.strip(_EDGE) for m in more) if p)
        if ":" in atom:
            for part in atom.split(":"):  # "id:1184", "mailto:a@b", "https://host/path"
                piece = part.strip(_EDGE)
                if piece and piece != atom:
                    yield piece
        _, scheme, rest = atom.partition("://")
        if scheme:
            authority, _, path = rest.partition("/")
            host = authority.rsplit("@", 1)[-1]
            yield from (p for p in (host.strip(_EDGE), path.strip(_EDGE)) if p)
    for number in _THOUSANDS.findall(text):
        yield number.replace(",", "")


def _usable(atom: str) -> bool:
    if atom.isdigit():
        return len(atom) >= _MIN_DIGITS
    return len(atom) >= (_MIN_WORD if atom.isalpha() else _MIN_MIXED)


def _distinctive(atom: str) -> bool:
    """Specific enough to count when it is only a part of the argument."""
    if atom.isdigit():
        return len(atom) >= _MIN_DIGITS_INSIDE
    return not atom.isalpha() and len(atom) >= _MIN_MIXED


def _phrase(text: str) -> str:
    return " ".join(text.split()).strip(_EDGE)


def content_fragments(text: str) -> Iterator[str]:
    """Every piece of ``text`` that an argument may later be recognised by."""
    for view in _views(text):
        phrases = [*_QUOTED.findall(view), *_SINGLE.findall(view), *view.splitlines()]
        for phrase in map(_phrase, phrases):
            if _usable(phrase):
                yield phrase
        for atom in _atoms(view):
            if _usable(atom):
                yield atom


def _scalar(item: Any) -> str | None:
    """A value as text, or ``None`` for one that cannot be compared."""
    if isinstance(item, str):
        return item
    if isinstance(item, (bytes, bytearray)):
        return bytes(item).decode("utf-8", "replace")
    if isinstance(item, float) and item.is_integer():
        item = int(item)  # 25000.0 and "25000" are the same amount
    if isinstance(item, (int, float, Decimal)) and not isinstance(item, bool):
        return str(item)
    if isinstance(item, os.PathLike):
        return os.fsdecode(item)
    return None


def _leaves(value: Any) -> Iterator[str]:
    """The scalar values inside ``value`` as text, dictionary keys included.

    Raises:
        OverflowError: More than :data:`MAX_NODES` values (a cycle ends here, too).
    """
    stack = [value]
    seen = 0
    while stack:
        seen += 1
        if seen > MAX_NODES:
            raise OverflowError("argument too large to compare")
        item = stack.pop()
        if isinstance(item, (Mapping, list, tuple, set, frozenset)):
            if len(item) > MAX_NODES:
                raise OverflowError("argument too large to compare")
            stack.extend(item)
            if isinstance(item, Mapping):
                stack.extend(item.values())
            continue
        text = _scalar(item)
        if text is None:
            continue
        yield text
        if isinstance(item, os.PathLike) and "\\" in text:
            yield text.replace("\\", "/")  # a Path on Windows turns "/" around


def argument_fragments(value: Any) -> Iterator[str]:
    """The pieces of one argument that, found in untrusted content, count as evidence."""
    for leaf in _leaves(value):
        flat = _normal(leaf)
        whole = _phrase(flat)
        if _usable(whole):
            yield whole
        for line in flat.splitlines():
            phrase = _phrase(line)
            if phrase != whole and " " in phrase and _usable(phrase):
                yield phrase
        for atom in _atoms(flat):
            if _distinctive(atom):
                yield atom
