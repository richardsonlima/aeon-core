"""Checks on the text that goes into an agent and the text that comes out.

A guardrail is a function ``(text) -> reason | None``: ``None`` lets the text through,
a string stops the run with that reason. ``Agent(input_guardrails=[...])`` checks every
user message of the turn before the first model call; ``output_guardrails=[...]`` checks
the final answer before it is accepted. A guardrail that raises stops the run too: a
check that could not run does not pass.

These are text checks, not a defence against prompt injection. A model can be steered by
a tool result whatever the prompt said; what stops it from acting on that is the gate,
which checks every tool call.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from aeon.adapters._common import get

__all__ = ["Guardrail", "Rejection", "deny_pattern", "max_length"]

Guardrail = Callable[[str], "str | None"]
Stage = Literal["input", "output"]


@dataclass(frozen=True)
class Rejection:
    """Why a guardrail stopped a run.

    Attributes:
        stage: ``input`` or ``output``.
        guardrail: The guardrail's name.
        reason: What it returned, or the type of the error it raised.
        length: Length of the text it rejected, in characters.
        digest: First 16 hex digits of the text's SHA-256, to match it without storing it.
    """

    stage: Stage
    guardrail: str
    reason: str
    length: int
    digest: str

    def to_dict(self) -> dict[str, Any]:
        """The rejection as a plain dict, for events and the audit log."""
        return {
            "stage": self.stage,
            "guardrail": self.guardrail,
            "reason": self.reason,
            "length": self.length,
            "digest": self.digest,
        }


def name_of(fn: Callable[..., Any]) -> str:
    """The name a guardrail or hook is recorded under."""
    return str(getattr(fn, "name", None) or getattr(fn, "__name__", repr(fn)))


def check(guardrails: Sequence[Guardrail], texts: Iterable[str], stage: Stage) -> Rejection | None:
    """Run every guardrail on every text; return the first rejection.

    A guardrail that raises rejects the text. Its error message is not kept, since it can
    repeat the text; only the error's type is. Any return value other than ``None``
    rejects, including ``""`` and ``False``.
    """
    for text in texts:
        for guardrail in guardrails:
            reason = _verdict(guardrail, text)
            if reason is not None:
                digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
                return Rejection(stage, name_of(guardrail), str(reason), len(text), digest)
    return None


def _verdict(guardrail: Guardrail, text: str) -> str | None:
    try:
        result: object = guardrail(text)
    except Exception as exc:
        return f"guardrail raised {type(exc).__name__}"
    if result is None or isinstance(result, str):
        return result
    return f"guardrail returned {type(result).__name__}, not a reason or None"


def user_texts(messages: Sequence[Any]) -> list[str]:
    """The text of every user message: string content, and the text blocks of a list."""
    out: list[str] = []
    for m in messages:
        if get(m, "role") != "user":
            continue
        content = get(m, "content")
        if isinstance(content, str):
            out.append(content)
        elif isinstance(content, list):
            out += [str(get(b, "text", "")) for b in content if get(b, "type") == "text"]
    return out


def deny_pattern(
    pattern: str | re.Pattern[str], reason: str | None = None, *, flags: int = re.IGNORECASE
) -> Guardrail:
    """Reject text that matches a regular expression.

    Args:
        pattern: The expression, searched anywhere in the text.
        reason: The rejection reason. Defaults to naming the pattern.
        flags: ``re`` flags; case-insensitive by default.

    Example:
        >>> no_keys = deny_pattern(r"sk-[A-Za-z0-9]{20,}", "looks like an API key")
        >>> no_keys("my key is sk-" + "a" * 24)
        'looks like an API key'
        >>> no_keys("hello") is None
        True
    """
    rx = pattern if isinstance(pattern, re.Pattern) else re.compile(pattern, flags)
    why = reason or f"matches {rx.pattern!r}"

    def guardrail(text: str) -> str | None:
        return why if rx.search(text) else None

    guardrail.name = "deny_pattern"  # type: ignore[attr-defined]
    return guardrail


def max_length(limit: int) -> Guardrail:
    """Reject text longer than ``limit`` characters.

    Example:
        >>> max_length(5)("too long")
        'longer than 5 characters (8)'
    """
    if limit < 0:
        raise ValueError("limit must not be negative")

    def guardrail(text: str) -> str | None:
        return f"longer than {limit} characters ({len(text)})" if len(text) > limit else None

    guardrail.name = "max_length"  # type: ignore[attr-defined]
    return guardrail
