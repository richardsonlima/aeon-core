"""A small JSON Schema checker for tool arguments, standard library only.

It covers the part of JSON Schema that tool input schemas use: ``type``, ``enum``,
``const``, ``properties``, ``required``, ``additionalProperties``, ``items``, sizes
(``minLength``, ``maxLength``, ``minItems``, ``maxItems``, ``minProperties``,
``maxProperties``, ``uniqueItems``), ranges (``minimum``, ``maximum``,
``exclusiveMinimum``, ``exclusiveMaximum``), ``allOf``, ``anyOf``, ``oneOf`` and local
``$ref``. Any other keyword that constrains a value (``pattern``, ``format``, ``not``,
``if``, ...) is not checked: :func:`unsupported` lists them so the caller can say so.

It never evaluates regular expressions, so a schema cannot make it backtrack. A step
budget and a depth limit bound its work; past them, or on a cyclic ``$ref``, it raises
:class:`SchemaError`.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = ["Problem", "SchemaError", "check", "unsupported"]

MAX_STEPS = 50_000
MAX_DEPTH = 64

# keywords that only describe, never constrain
_ANNOTATIONS = frozenset(
    {
        "$schema",
        "$id",
        "$comment",
        "$defs",
        "definitions",
        "title",
        "description",
        "default",
        "examples",
        "deprecated",
        "readOnly",
        "writeOnly",
    }
)
_CHECKED = frozenset(
    {
        "type",
        "enum",
        "const",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "minProperties",
        "maxProperties",
        "uniqueItems",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "allOf",
        "anyOf",
        "oneOf",
        "$ref",
    }
)
# another part of the schema may declare a property: no "extra" note next to these
_COMBINED = frozenset({"allOf", "anyOf", "oneOf", "$ref", "patternProperties"})
_RANGE = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")
_SAFE = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")


class SchemaError(ValueError):
    """The schema cannot be checked: malformed, cyclic, or over the work budget."""


@dataclass(frozen=True)
class Problem:
    """One way the value does not fit the schema.

    ``extra`` marks a property the schema does not declare but does not forbid. The
    message names paths and expectations, never the value itself.
    """

    path: str
    message: str
    extra: bool = False

    def __str__(self) -> str:
        return f"{self.path or '/'}: {self.message}"


def _name(key: Any) -> str:
    """A property name safe for a reason string: other characters become ``?``."""
    text = "".join(c if c in _SAFE else "?" for c in str(key)[:40])
    return text + ("..." if len(str(key)) > 40 else "")


def _type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    return "a non-JSON value"  # never a JSON type name, so it is never walked


def _is(value: Any, kind: str) -> bool:
    actual = _type_of(value)
    if kind == "number":  # an int of any size; a float only when finite
        return actual == "integer" or (actual == "number" and math.isfinite(value))
    if kind == "integer":  # 1.0 is an integer in JSON Schema
        return actual == "integer" or (
            actual == "number" and math.isfinite(value) and value.is_integer()
        )
    return actual == kind


def _number(schema: Mapping[str, Any], key: str) -> int | float | None:
    """A numeric bound as given: never through float(), so a huge int stays exact."""
    bound = schema.get(key)
    if isinstance(bound, bool) or not isinstance(bound, (int, float)):
        return None
    if isinstance(bound, float) and not math.isfinite(bound):
        return None
    return bound


def _show(number: int | float) -> str:
    """A bound for a message, short even when the number is huge."""
    if isinstance(number, int) and number.bit_length() > 64:
        return "a very large number"  # str() of a huge int is slow or refused
    return f"{number:g}" if isinstance(number, float) else str(number)


class _Checker:
    def __init__(self, root: Any, max_steps: int, max_depth: int, hide_keys: bool = False) -> None:
        self.root = root
        self.hide_keys = hide_keys
        self.steps = max_steps
        self.max_depth = max_depth
        self.resolving: set[tuple[str, int]] = set()
        self.enums: dict[int, set[str]] = {}
        self.keyed: dict[int, str] = {}  # values live as long as the check: ids are stable

    def tick(self, depth: int) -> None:
        self.steps -= 1
        if self.steps < 0:
            raise SchemaError("schema check over its step budget")
        if depth > self.max_depth:
            raise SchemaError("schema or value nested too deeply")

    def key(self, value: Any, depth: int = 0) -> str:
        """Canonical JSON of a value: 1 and 1.0 are equal, True and 1 are not.

        Ints stay exact at any size. Each node costs a step; depth is bounded.
        """

        def norm(v: Any, d: int) -> Any:
            self.tick(d)
            if isinstance(v, bool) or v is None or isinstance(v, str):
                return v
            if isinstance(v, int):
                return ["i", hex(v)]  # hex: exact, and not capped like str() of an int
            if isinstance(v, float):
                if not math.isfinite(v):
                    return ["x", repr(v)]
                return ["i", hex(int(v))] if v.is_integer() else ["f", repr(v)]
            if isinstance(v, Mapping):
                return {str(k): norm(x, d + 1) for k, x in v.items()}
            if isinstance(v, (list, tuple)):
                return [norm(x, d + 1) for x in v]
            return ["?", type(v).__name__]

        if isinstance(value, (Mapping, list, tuple)) and id(value) in self.keyed:
            return self.keyed[id(value)]
        text = json.dumps(norm(value, depth), sort_keys=True, separators=(",", ":"))
        if isinstance(value, (Mapping, list, tuple)):
            self.keyed[id(value)] = text
        return text

    def keys(self, values: list[Any]) -> set[str]:
        """Keys of an ``enum``, computed once per check."""
        found = self.enums.get(id(values))
        if found is None:
            found = self.enums[id(values)] = {self.key(v) for v in values}
        return found

    def resolve(self, ref: Any) -> Any:
        if not isinstance(ref, str) or not (ref == "#" or ref.startswith("#/")):
            return True  # a remote reference is not checked: see unsupported()
        node: Any = self.root
        for raw in ref[2:].split("/") if ref != "#" else ():
            part = raw.replace("~1", "/").replace("~0", "~")
            if isinstance(node, Mapping) and part in node:
                node = node[part]
            elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
                node = node[int(part)]
            else:
                raise SchemaError(f"$ref {_name(ref)} points nowhere")
        return node

    def run(
        self, schema: Any, value: Any, path: str, depth: int, extras: bool
    ) -> Iterator[Problem]:
        self.tick(depth)
        if schema is True or schema == {}:
            return
        if schema is False:
            yield Problem(path, "no value is allowed here")
            return
        if not isinstance(schema, Mapping):
            raise SchemaError(f"schema at {path or '/'} is not an object")
        if "$ref" in schema:
            key = (str(schema["$ref"]), id(value))
            if key in self.resolving:
                raise SchemaError("cyclic $ref")
            self.resolving.add(key)
            try:
                # the referring schema may declare more properties: no "extra" from the target
                inner = extras and "properties" not in schema
                yield from self.run(self.resolve(schema["$ref"]), value, path, depth + 1, inner)
            finally:
                self.resolving.discard(key)
        yield from self.basic(schema, value, path)
        yield from self.combine(schema, value, path, depth)
        if _type_of(value) == "object":
            yield from self.object(schema, value, path, depth, extras)
        elif _type_of(value) == "array":
            yield from self.array(schema, value, path, depth, extras)

    def basic(self, schema: Mapping[str, Any], value: Any, path: str) -> Iterator[Problem]:
        kinds = schema.get("type")
        if isinstance(kinds, str):
            kinds = [kinds]
        if isinstance(kinds, list) and kinds and not any(_is(value, k) for k in kinds):
            want = " or ".join(str(k) for k in kinds)
            yield Problem(path, f"expected {want}, got {_type_of(value)}")
            return  # the rest would only repeat the type problem
        enum = schema.get("enum")
        if isinstance(enum, list) and self.key(value) not in self.keys(enum):
            yield Problem(path, "not one of the allowed values")
        if "const" in schema and self.key(value) != self.key(schema["const"]):
            yield Problem(path, "not the required constant")
        if isinstance(value, str):
            low, high = _number(schema, "minLength"), _number(schema, "maxLength")
            if low is not None and len(value) < low:
                yield Problem(path, f"shorter than {_show(low)} characters")
            if high is not None and len(value) > high:
                yield Problem(path, f"longer than {_show(high)} characters")
        if _is(value, "number"):
            yield from self.range(schema, value, path)
        elif isinstance(value, float) and any(_number(schema, k) is not None for k in _RANGE):
            yield Problem(path, "not a finite number")  # NaN compares false with any bound

    def range(self, schema: Mapping[str, Any], number: int | float, path: str) -> Iterator[Problem]:
        # int and float compare exactly in Python, so no conversion is needed
        low, high = _number(schema, "minimum"), _number(schema, "maximum")
        xlow, xhigh = _number(schema, "exclusiveMinimum"), _number(schema, "exclusiveMaximum")
        if schema.get("exclusiveMinimum") is True:  # the older boolean form
            xlow, low = low, None
        if schema.get("exclusiveMaximum") is True:
            xhigh, high = high, None
        if low is not None and number < low:
            yield Problem(path, f"below the minimum {_show(low)}")
        if high is not None and number > high:
            yield Problem(path, f"above the maximum {_show(high)}")
        if xlow is not None and number <= xlow:
            yield Problem(path, f"not above {_show(xlow)}")
        if xhigh is not None and number >= xhigh:
            yield Problem(path, f"not below {_show(xhigh)}")

    def combine(
        self, schema: Mapping[str, Any], value: Any, path: str, depth: int
    ) -> Iterator[Problem]:
        # inside a combinator, a property another branch declares is not "extra"
        for sub in _list(schema.get("allOf")):
            yield from (p for p in self.run(sub, value, path, depth + 1, False) if not p.extra)
        branches = _list(schema.get("anyOf"))
        if branches and not any(self.fits(b, value, path, depth) for b in branches):
            yield Problem(path, "fits none of the anyOf alternatives")
        branches = _list(schema.get("oneOf"))
        if branches:
            hits = sum(1 for b in branches if self.fits(b, value, path, depth))
            if hits != 1:
                yield Problem(path, f"fits {hits} of the oneOf alternatives, not exactly 1")

    def fits(self, schema: Any, value: Any, path: str, depth: int) -> bool:
        return not any(not p.extra for p in self.run(schema, value, path, depth + 1, False))

    def object(
        self,
        schema: Mapping[str, Any],
        value: Mapping[str, Any],
        path: str,
        depth: int,
        extras: bool,
    ) -> Iterator[Problem]:
        props = schema.get("properties")
        props = props if isinstance(props, Mapping) else {}
        yield from _object_size(schema, value, path)
        more = schema.get("additionalProperties", True)
        for key in sorted(value, key=str):
            shown = "*" if self.hide_keys and key not in props else _name(key)
            here = f"{path}/{shown}"
            if key in props:
                yield from self.run(props[key], value[key], here, depth + 1, extras)
            elif "patternProperties" in schema:
                continue  # a pattern may cover it, and patterns are not evaluated
            elif more is False:
                yield Problem(path, f"property {shown} is not allowed")
            elif isinstance(more, Mapping):
                yield from self.run(more, value[key], here, depth + 1, extras)
            elif extras and props and not _COMBINED.intersection(schema):
                yield Problem(path, f"property {shown} is not declared", extra=True)

    def array(
        self, schema: Mapping[str, Any], value: Sequence[Any], path: str, depth: int, extras: bool
    ) -> Iterator[Problem]:
        low, high = _number(schema, "minItems"), _number(schema, "maxItems")
        if low is not None and len(value) < low:
            yield Problem(path, f"fewer than {_show(low)} items")
        if high is not None and len(value) > high:
            yield Problem(path, f"more than {_show(high)} items")
        if schema.get("uniqueItems") is True and len({self.key(v) for v in value}) != len(value):
            yield Problem(path, "items are not unique")
        items = schema.get("items")
        if isinstance(items, (Mapping, bool)):
            for i, item in enumerate(value):
                yield from self.run(items, item, f"{path}/{i}", depth + 1, extras)


def _object_size(
    schema: Mapping[str, Any], value: Mapping[str, Any], path: str
) -> Iterator[Problem]:
    for name in _list(schema.get("required")):
        if isinstance(name, str) and name not in value:
            yield Problem(path, f"missing required property {_name(name)}")
    low, high = _number(schema, "minProperties"), _number(schema, "maxProperties")
    if low is not None and len(value) < low:
        yield Problem(path, f"fewer than {_show(low)} properties")
    if high is not None and len(value) > high:
        yield Problem(path, f"more than {_show(high)} properties")


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def check(
    schema: Any,
    value: Any,
    *,
    max_steps: int = MAX_STEPS,
    max_depth: int = MAX_DEPTH,
    hide_keys: bool = False,
) -> list[Problem]:
    """Every way ``value`` does not fit ``schema``, in a stable order.

    A property the schema does not declare comes back with ``extra=True`` when the
    schema lists properties, does not forbid others and does not combine subschemas
    (``allOf``, ``anyOf``, ``oneOf``, ``$ref``); it is not an error in JSON Schema, only
    worth a look.

    With ``hide_keys``, a property name the schema does not declare shows as ``*`` in
    paths and messages, for values whose keys are data (a result keyed by e-mail).

    Raises:
        SchemaError: The schema is malformed, has a cyclic ``$ref`` or a ``$ref`` that
            points nowhere, or the check went over ``max_steps`` or ``max_depth``.
    """
    checker = _Checker(schema, max_steps, max_depth, hide_keys)
    return list(checker.run(schema, value, "", 0, True))


def _scan(key: Any, sub: Any, found: set[str], stack: list[Any]) -> None:
    """One keyword of a schema node: note it if unchecked, queue its subschemas."""
    if key in ("properties", "$defs", "definitions") and isinstance(sub, Mapping):
        stack.extend(sub.values())
    elif key == "items" and isinstance(sub, list):
        found.add("items (array form)")
    elif key == "$ref" and not (isinstance(sub, str) and sub.startswith("#")):
        found.add("$ref")
    elif key not in _CHECKED and key not in _ANNOTATIONS:
        found.add(str(key))
    elif key in _ANNOTATIONS or key in ("enum", "const", "required"):
        return  # values and descriptions, not schemas
    elif isinstance(sub, (Mapping, list)):
        stack.append(sub)


def unsupported(schema: Any, *, max_nodes: int = MAX_STEPS) -> list[str]:
    """The constraining keywords in ``schema`` that :func:`check` does not check, sorted.

    A remote ``$ref`` (one that does not start with ``#``) is listed as ``$ref``.
    """
    found: set[str] = set()
    stack: list[Any] = [schema]
    seen = 0
    while stack and seen < max_nodes:
        node = stack.pop()
        seen += 1
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, Mapping):
            for key, sub in node.items():
                _scan(key, sub, found, stack)
    return sorted(found)
