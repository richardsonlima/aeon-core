"""Pinned tool definitions: digests of what a tool says about itself, and the lock file.

A tool of a third-party server is described by a name, a description, annotations and
schemas. Whoever controls those texts controls part of what the model reads, so the pin
records both the digests and the whole approved definition, and a later listing is
compared with it. Stdlib only.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import math
import os
import re
import tempfile
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from aeon.adapters._common import get

__all__ = [
    "MAX_DEFINITION_BYTES",
    "MAX_DESCRIPTION_CHARS",
    "MAX_SCHEMA_DEPTH",
    "PinChange",
    "PinStore",
    "ToolDefinitionError",
    "ToolPin",
    "normalize_tool",
    "tool_digest",
]

MAX_DESCRIPTION_CHARS = 16_384
"""The longest tool description accepted, in characters."""

MAX_SCHEMA_DEPTH = 32
"""The deepest nesting accepted in a tool definition."""

MAX_DEFINITION_BYTES = 262_144
"""The largest serialized tool definition accepted, in bytes."""

_MAX_NODES = 50_000
_LOCK_VERSION = 1
_NOT_SCALAR = object()
NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
DESC_FIELDS = ("name", "title", "description", "annotations")
SCHEMA_FIELDS = ("inputSchema", "outputSchema")
FIELDS = DESC_FIELDS + SCHEMA_FIELDS

ChangeKind = Literal["pinned", "drift", "unpinned"]


class ToolDefinitionError(ValueError):
    """A tool definition that cannot be pinned. ``code`` is a short machine-readable reason."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code


# -- normalisation and digests ---------------------------------------------------------


def _scalar(value: Any) -> Any:
    """``value`` if it is a JSON scalar (normalised), else the ``_NOT_SCALAR`` marker."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return str(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ToolDefinitionError("invalid_definition", "non-finite number")
        # 1.0 and 1 are the same JSON number: they must not change a digest
        if value.is_integer() and abs(value) < 2**53:
            return int(value)
        return value
    return _NOT_SCALAR


def _as_data(value: Any) -> Any:
    """An SDK object (pydantic model, dataclass, plain object) as dict data."""
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(by_alias=True, mode="json")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    attrs = getattr(value, "__dict__", None)
    if isinstance(attrs, dict):
        return {k: v for k, v in attrs.items() if not k.startswith("_")}
    raise ToolDefinitionError("invalid_definition", f"unsupported type {type(value).__name__}")


def _plain(value: Any, depth: int, budget: list[int]) -> Any:
    """``value`` as plain JSON data (dict, list, str, int, float, bool, None)."""
    budget[0] -= 1
    if budget[0] < 0:
        raise ToolDefinitionError("too_large", "definition has too many nodes")
    if depth > MAX_SCHEMA_DEPTH:
        raise ToolDefinitionError(
            "too_deep", f"definition is nested deeper than {MAX_SCHEMA_DEPTH}"
        )
    scalar = _scalar(value)
    if scalar is not _NOT_SCALAR:
        return scalar
    if isinstance(value, (list, tuple)):
        return [_plain(v, depth + 1, budget) for v in value]
    if not isinstance(value, Mapping):
        value = _as_data(value)
    out: dict[str, Any] = {}
    for k, v in value.items():
        if not isinstance(k, str):
            raise ToolDefinitionError("invalid_definition", "non-string key")
        out[k] = _plain(v, depth + 1, budget)
    return out


def _field(tool: Any, snake: str, camel: str) -> Any:
    """Read a field under its snake_case (v2) or camelCase (v1) name."""
    a, b = get(tool, snake), get(tool, camel)
    if a is not None and b is not None and _plain(a, 0, [_MAX_NODES]) != _plain(b, 0, [_MAX_NODES]):
        raise ToolDefinitionError("ambiguous_fields", f"{snake} and {camel} disagree")
    return a if a is not None else b


def _canonical(obj: Any) -> str:
    """Strict canonical JSON: sorted keys, no spaces, no NaN, nothing stringified."""
    try:
        return json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (ValueError, TypeError, RecursionError) as exc:
        raise ToolDefinitionError("invalid_definition", type(exc).__name__) from None


def _sha256(text: str) -> str:
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError:
        raise ToolDefinitionError("invalid_definition", "text is not valid Unicode") from None
    return hashlib.sha256(raw).hexdigest()


def normalize_tool(tool: Any) -> dict[str, Any]:
    """The pinned fields of ``tool`` as plain JSON data, in both the v1 and v2 shapes.

    ``_meta``, ``icons`` and cache fields are not read. Annotations drop ``None`` values so
    the two shapes agree.

    Raises:
        ToolDefinitionError: Missing or non-string name, a field of the wrong type, a
            definition that is too deep, too large or not JSON data.
    """
    budget = [_MAX_NODES]
    name = get(tool, "name")
    if not isinstance(name, str):
        raise ToolDefinitionError("invalid_definition", "tool has no string name")
    title = _plain(get(tool, "title"), 0, budget)
    description = _plain(get(tool, "description"), 0, budget)
    annotations = _plain(get(tool, "annotations"), 0, budget)
    input_schema = _plain(_field(tool, "input_schema", "inputSchema"), 0, budget)
    output_schema = _plain(_field(tool, "output_schema", "outputSchema"), 0, budget)
    if title is not None and not isinstance(title, str):
        raise ToolDefinitionError("invalid_definition", "title is not a string")
    if description is not None and not isinstance(description, str):
        raise ToolDefinitionError("invalid_definition", "description is not a string")
    if description is not None and len(description) > MAX_DESCRIPTION_CHARS:
        raise ToolDefinitionError("description_too_long", "description is too long")
    if annotations is not None:
        if not isinstance(annotations, dict):
            raise ToolDefinitionError("invalid_definition", "annotations is not an object")
        annotations = {k: v for k, v in annotations.items() if v is not None}
    for schema in (input_schema, output_schema):
        if schema is not None and not isinstance(schema, dict):
            raise ToolDefinitionError("invalid_definition", "schema is not an object")
    definition = {
        "name": name,
        "title": title,
        "description": description,
        "annotations": annotations,
        "inputSchema": input_schema,
        "outputSchema": output_schema,
    }
    if len(_canonical(definition).encode("utf-8", "replace")) > MAX_DEFINITION_BYTES:
        raise ToolDefinitionError("too_large", "definition is too large")
    return definition


def _digests(definition: Mapping[str, Any]) -> tuple[str, str]:
    desc = {k: definition.get(k) for k in DESC_FIELDS}
    schema = {k: definition.get(k) for k in SCHEMA_FIELDS}
    return _sha256(_canonical(desc)), _sha256(_canonical(schema))


def tool_digest(tool: Any) -> tuple[str, str]:
    """``(desc_sha256, schema_sha256)`` of a tool definition (a dict or an SDK object).

    The first covers ``name``, ``title``, ``description`` and ``annotations``; the second
    covers ``inputSchema`` and ``outputSchema``. Each is the sha256 of strict canonical
    JSON (sorted keys, no spaces, no NaN, nothing stringified), so the order of keys and
    ``1`` against ``1.0`` do not change a digest, while any other change in the text does.

    Raises:
        ToolDefinitionError: See :func:`normalize_tool`.
    """
    return _digests(normalize_tool(tool))


# -- pins and changes ------------------------------------------------------------------


@dataclass(frozen=True)
class ToolPin:
    """The digests and the full definition of one tool of one server, as approved.

    ``reviewed`` is true when a person approved it (:meth:`PinStore.approve` or
    :meth:`PinStore.review`) and false when it was pinned at first sight by
    ``pin_policy="record"`` (trust on first use).
    """

    server: str
    tool: str
    desc_sha256: str
    schema_sha256: str
    definition: dict[str, Any] = field(compare=False, hash=False, repr=False)
    reviewed: bool = field(default=False, compare=False)

    @property
    def digests(self) -> tuple[str, str]:
        return (self.desc_sha256, self.schema_sha256)

    @classmethod
    def from_tool(cls, server: str, tool: Any) -> ToolPin:
        """Pin ``tool`` (a dict or an SDK object) of ``server``.

        Raises:
            ToolDefinitionError: See :func:`normalize_tool`.
        """
        definition = normalize_tool(tool)
        desc, schema = _digests(definition)
        return cls(server, definition["name"], desc, schema, definition)

    def to_dict(self) -> dict[str, Any]:
        return {
            "desc_sha256": self.desc_sha256,
            "schema_sha256": self.schema_sha256,
            "definition": self.definition,
            "reviewed": self.reviewed,
        }


@dataclass(frozen=True)
class PinChange:
    """What a listing showed against the pins.

    ``kind`` is ``pinned`` (first sight, recorded), ``drift`` (a pinned tool whose digest
    changed) or ``unpinned`` (not pinned and not recorded). ``changed`` names the fields of
    the definition that differ from the pin.
    """

    server: str
    tool: str
    kind: ChangeKind
    changed: tuple[str, ...]
    old: ToolPin | None
    new: ToolPin

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "tool": self.tool,
            "kind": self.kind,
            "changed": list(self.changed),
            "old_desc_sha256": self.old.desc_sha256 if self.old else None,
            "old_schema_sha256": self.old.schema_sha256 if self.old else None,
            "new_desc_sha256": self.new.desc_sha256,
            "new_schema_sha256": self.new.schema_sha256,
        }


def _changed_fields(old: ToolPin | None, new: ToolPin) -> tuple[str, ...]:
    if old is None:
        return ()
    return tuple(
        k for k in FIELDS if _canonical(old.definition.get(k)) != _canonical(new.definition.get(k))
    )


# -- the lock file ---------------------------------------------------------------------


def _valid_entry(server: str, tool: str, entry: Any) -> ToolPin | None:
    """The pin of one lock-file entry, or ``None`` if it was tampered with or is malformed."""
    if not isinstance(entry, dict) or not NAME_RE.fullmatch(tool):
        return None
    if not NAME_RE.fullmatch(server) or "__" in server:
        return None
    definition = entry.get("definition")
    desc, schema = entry.get("desc_sha256"), entry.get("schema_sha256")
    if not isinstance(definition, dict) or not isinstance(desc, str) or not isinstance(schema, str):
        return None
    try:
        pin = ToolPin.from_tool(server, definition)
    except ToolDefinitionError:
        return None
    if pin.tool != tool or pin.definition != definition:
        return None
    if (pin.desc_sha256, pin.schema_sha256) != (desc, schema):
        return None
    return replace(pin, reviewed=entry.get("reviewed") is True)


class PinStore:
    """The approved definitions of the tools of one or more servers, kept in a JSON file.

    By convention the file is ``aeon-mcp.lock.json``. An entry counts only if its stored
    digests match its stored definition, so an entry edited by hand without recomputing
    both is treated as unpinned (it is listed in :attr:`invalid`), never as approved. The
    file does not prove who wrote it: someone who can edit it can approve anything, so keep
    it out of the agent's reach.

    The store also remembers what the last listings showed that differs from the pins
    (:meth:`diff`), so an operator can review it and call :meth:`approve`.
    """

    def __init__(self, pins: Iterable[ToolPin] = (), *, path: str | os.PathLike[str] | None = None):
        self._lock = threading.RLock()
        self._pins: dict[tuple[str, str], ToolPin] = {}
        self._pending: dict[tuple[str, str], ToolPin] = {}
        self.path: Path | None = Path(path) if path is not None else None
        self.invalid: list[tuple[str, str]] = []
        for pin in pins:
            self._pins[(pin.server, pin.tool)] = pin

    # -- file ----------------------------------------------------------------------------

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> PinStore:
        """Read a lock file. A missing file is an empty store.

        Entries that fail the digest check are skipped and listed in :attr:`invalid`.

        Raises:
            ValueError: The file is not valid JSON, or not a lock file of a known version.
                A file that cannot be read is never taken for an empty approval.
        """
        store = cls(path=path)
        try:
            text = Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return store
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"cannot read lock file {path}: {type(exc).__name__}") from None
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            raise ValueError(f"lock file {path} is not valid JSON") from None
        if not isinstance(data, dict) or data.get("version") != _LOCK_VERSION:
            raise ValueError(f"lock file {path} is not a version {_LOCK_VERSION} lock file")
        servers = data.get("servers")
        if not isinstance(servers, dict):
            raise ValueError(f"lock file {path} has no 'servers' object")
        for server, tools in servers.items():
            if not isinstance(tools, dict):
                store.invalid.append((str(server), ""))
                continue
            for tool, entry in tools.items():
                pin = _valid_entry(str(server), str(tool), entry)
                if pin is None:
                    store.invalid.append((str(server), str(tool)))
                else:
                    store._pins[(pin.server, pin.tool)] = pin
        return store

    def save(self, path: str | os.PathLike[str] | None = None) -> None:
        """Write the pins to ``path`` (default: the path given to the store), atomically.

        The file is written next to its final name and moved over it, so a reader sees the
        old file or the new one. Entries that failed the digest check on load are not
        written back.

        Raises:
            ValueError: No path was given and the store has none.
        """
        target = Path(path) if path is not None else self.path
        if target is None:
            raise ValueError("no path to save the lock file to")
        with self._lock:
            servers: dict[str, dict[str, Any]] = {}
            for (server, tool), pin in sorted(self._pins.items()):
                servers.setdefault(server, {})[tool] = pin.to_dict()
        text = json.dumps(
            {"version": _LOCK_VERSION, "servers": servers},
            sort_keys=True,
            indent=2,
            ensure_ascii=False,
        )
        directory = target.parent if str(target.parent) else Path(".")
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".aeon-mcp-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    # -- pins ----------------------------------------------------------------------------

    def get(self, server: str, tool: str) -> ToolPin | None:
        """The approved pin of ``tool`` of ``server``, if any."""
        with self._lock:
            return self._pins.get((server, tool))

    def pins(self) -> list[ToolPin]:
        """All approved pins, ordered by server and tool."""
        with self._lock:
            return [p for _, p in sorted(self._pins.items())]

    def pin(self, pin: ToolPin) -> None:
        """Approve ``pin``, replacing any earlier pin of that tool."""
        with self._lock:
            key = (pin.server, pin.tool)
            self._pins[key] = pin
            self._pending.pop(key, None)

    def observe(self, pin: ToolPin) -> None:
        """Note what a listing showed. Only a definition that differs from the pin is kept."""
        with self._lock:
            key = (pin.server, pin.tool)
            current = self._pins.get(key)
            if current is not None and current.digests == pin.digests:
                self._pending.pop(key, None)
            else:
                self._pending[key] = pin

    def diff(self) -> list[PinChange]:
        """What the listings showed that is not approved: changed and not yet pinned tools."""
        with self._lock:
            out: list[PinChange] = []
            for (server, tool), new in sorted(self._pending.items()):
                old = self._pins.get((server, tool))
                kind: ChangeKind = "drift" if old is not None else "unpinned"
                out.append(PinChange(server, tool, kind, _changed_fields(old, new), old, new))
            return out

    def approve(self, server: str, tools: Iterable[str] | None = None) -> list[PinChange]:
        """Approve what the last listings showed for ``server`` (all tools, or ``tools``).

        The shown definition replaces the pin. Call :meth:`save` to keep it. This is an
        operator action: code that can call it can approve anything.

        Raises:
            KeyError: A named tool has nothing waiting for approval.
            TypeError: ``tools`` is a single string.
        """
        if isinstance(tools, str):
            raise TypeError("tools must be a collection of names, not one string")
        with self._lock:
            wanted = None if tools is None else set(tools)
            pending = {t: p for (s, t), p in self._pending.items() if s == server}
            if wanted is not None and wanted - pending.keys():
                missing = ", ".join(sorted(wanted - pending.keys()))
                raise KeyError(f"nothing to approve for {server}: {missing}")
            approved = [c for c in self.diff() if c.server == server and c.tool in pending]
            approved = [c for c in approved if wanted is None or c.tool in wanted]
            for change in approved:
                self.pin(replace(change.new, reviewed=True))
            return approved

    def unreviewed(self, server: str | None = None) -> list[ToolPin]:
        """Pins taken at first sight that no person has reviewed, by server and tool."""
        with self._lock:
            return [
                p
                for (s, _), p in sorted(self._pins.items())
                if not p.reviewed and (server is None or s == server)
            ]

    def review(self, server: str, tools: Iterable[str] | None = None) -> list[ToolPin]:
        """Mark unreviewed pins of ``server`` (all, or ``tools``) as reviewed by a person.

        The definitions do not change. Call :meth:`save` to keep it. This is an operator
        action, like :meth:`approve`.

        Raises:
            KeyError: A named tool has no unreviewed pin.
            TypeError: ``tools`` is a single string.
        """
        if isinstance(tools, str):
            raise TypeError("tools must be a collection of names, not one string")
        with self._lock:
            waiting = {p.tool: p for p in self.unreviewed(server)}
            wanted = set(waiting) if tools is None else set(tools)
            if wanted - waiting.keys():
                missing = ", ".join(sorted(wanted - waiting.keys()))
                raise KeyError(f"nothing to review for {server}: {missing}")
            done = [replace(waiting[t], reviewed=True) for t in sorted(wanted)]
            for pin in done:
                self._pins[(pin.server, pin.tool)] = pin
            return done
