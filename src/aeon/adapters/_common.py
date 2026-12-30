"""Shared helpers for the framework adapters (no SDK imports)."""

from __future__ import annotations

import copy
import inspect
import json
import logging
import math
import types
import typing
from collections.abc import Callable, Mapping
from typing import Any

from aeon.axioms import ActionBlocked

logger = logging.getLogger(__name__)

_JSON_TYPES: dict[Any, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    tuple: "array",
    set: "array",
    dict: "object",
}


def get(obj: Any, key: str, default: Any = None) -> Any:
    """Read ``key`` from a mapping or an attribute, so SDK objects and dicts both work."""
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def blocked_message(exc: ActionBlocked) -> str:
    d = exc.decision
    why = "; ".join(d.reasons) or d.gate_error or "blocked"
    return f"Æon blocked this action: {why}"


def as_text(result: Any) -> str:
    """Render a tool result for the model: strings as-is, everything else as JSON."""
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, default=str)
    except (TypeError, ValueError):
        return str(result)


def text_of(content: Any) -> str:
    """The text of a model's ``content``: a string, or the text parts of a list, joined.

    Some compatible servers answer with a list of parts where the API has a string. Parts
    of another type (an image, a reasoning part) add nothing.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return "".join(part if isinstance(part, str) else _part_text(part) for part in content)
    return _part_text(content)


def _part_text(part: Any) -> str:
    text = get(part, "text")
    known = get(part, "type") in (None, "text", "output_text")
    return text if known and isinstance(text, str) else ""


def parse_arguments(raw: Any) -> dict[str, Any]:
    """Decode tool-call arguments. Raises ``ValueError`` with a model-readable message."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError) as exc:  # RecursionError: nested too deep
        raise ValueError(f"invalid JSON arguments: {exc}") from None
    if not isinstance(value, dict):
        raise ValueError(f"arguments must be a JSON object, got {type(value).__name__}")
    return value


def _json_type(annotation: Any) -> dict[str, Any]:
    origin = typing.get_origin(annotation)
    if origin is typing.Union or origin is types.UnionType:
        options = [a for a in typing.get_args(annotation) if a is not type(None)]
        return _json_type(options[0]) if len(options) == 1 else {}
    if origin is typing.Literal:
        return {"enum": list(typing.get_args(annotation))}
    base = origin or annotation
    name = _JSON_TYPES.get(base)
    if name is None:
        return {}
    schema: dict[str, Any] = {"type": name}
    args = typing.get_args(annotation)
    if name == "array" and args and args[0] is not Ellipsis:
        item = _json_type(args[0])
        if item:
            schema["items"] = item
    return schema


def parameters_schema(
    fn: Callable[..., Any], *, exclude: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """A JSON schema for ``fn``'s parameters, from its signature and type hints.

    Parameters named in ``exclude`` are left out (``session_state`` for tools: the agent
    fills it in, the model never sees it).

    A function with a private ``_aeon_schema`` attribute (a dict with ``description`` and
    ``parameters``) gets a copy of ``parameters`` instead: the tools of an MCP server
    carry the schema the server declared. No other function is affected.
    """
    declared = _declared_schema(fn)
    if declared is not None:
        parameters: dict[str, Any] = copy.deepcopy(declared["parameters"])
        return parameters
    try:
        hints = typing.get_type_hints(fn)
    except Exception:  # unresolvable forward references: fall back to untyped params
        logger.debug("could not resolve type hints for %r", fn, exc_info=True)
        hints = {}
    properties: dict[str, Any] = {}
    required: list[str] = []
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        params = ()  # type: ignore[assignment]
    for p in params:
        if p.name in {"self", "cls"} or p.name in exclude:
            continue
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        properties[p.name] = _json_type(hints.get(p.name, p.annotation))
        if p.default is inspect.Parameter.empty:
            required.append(p.name)
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


TOOL_INJECTED = frozenset({"session_state"})


def takes_session_state(fn: Callable[..., Any]) -> bool:
    """Whether ``fn`` names a ``session_state`` parameter (``**kwargs`` does not count)."""
    try:
        param = inspect.signature(fn).parameters.get("session_state")
    except (TypeError, ValueError):
        return False
    return param is not None and param.kind in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)


def _declared_schema(fn: Callable[..., Any]) -> dict[str, Any] | None:
    """The ``_aeon_schema`` of ``fn`` when it is well formed, else ``None``.

    Internal hook for functions that bring their own model-facing text and schema (the
    tools of ``aeon.mcp.GatedMcp``). Not public API.
    """
    declared = getattr(fn, "_aeon_schema", None)
    if (
        isinstance(declared, dict)
        and isinstance(declared.get("description"), str)
        and isinstance(declared.get("parameters"), dict)
    ):
        return declared
    return None


def description(fn: Callable[..., Any]) -> str:
    declared = _declared_schema(fn)
    if declared is not None:
        return str(declared["description"])  # the full text, not the first line
    doc = inspect.getdoc(fn) or ""
    return doc.strip().splitlines()[0] if doc.strip() else ""


_MOST_TOKENS = 10**12  # per reply: far above any real one, far below what SQLite can store


def token_count(value: Any) -> int | None:
    """A token count as the server sent it, or ``None`` when it cannot be one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        value = math.ceil(value)
    return min(value, _MOST_TOKENS) if value >= 0 else None


def total_tokens(usage: Any) -> int | None:
    """Total tokens from an SDK usage object, across the OpenAI and Anthropic shapes.

    The numbers come from the server, so a negative, non-finite or non-numeric one is
    ignored: it must not take tokens off the budget. A total that is missing, unusable or
    zero falls back to the sum of the parts.
    """
    if usage is None:
        return None
    total = token_count(get(usage, "total_tokens"))
    if total:
        return total
    parts = [
        token_count(get(usage, k))
        for k in ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens")
    ]
    known = [p for p in parts if p is not None]
    return min(sum(known), _MOST_TOKENS) if known else total
