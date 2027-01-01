"""Configuration from ``aeon.toml`` or ``[tool.aeon]`` in ``pyproject.toml``.

``AEON_*`` environment variables take precedence. New installs default to shadow mode.
"""

from __future__ import annotations

import atexit
import importlib.util
import logging
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised on 3.10 only
    import tomli as tomllib

from aeon.axioms._gate import AxiomRegistry, AxiomSpec, Gate, _same_rule, capture
from aeon.axioms._types import Mode

DEFAULT_AUDIT = ".aeon/audit.jsonl"
logger = logging.getLogger(__name__)

CONFIG_NAMES = ("aeon.toml", ".aeon.toml")


@dataclass
class Config:
    """Resolved Aeon settings. ``root`` is the directory relative paths resolve against."""

    mode: str = "shadow"
    audit: str = DEFAULT_AUDIT
    fsync: bool = False
    audit_key_file: str | None = None
    audit_require_key: bool = False
    audit_protect_key: bool = False
    include_args: bool = False
    axioms: list[str] = field(default_factory=list)
    budget: dict[str, Any] = field(default_factory=dict)
    environment: str = "dev"
    max_blast_radius: str = "staging"
    runtime: dict[str, Any] = field(default_factory=dict)
    source: str | None = None
    root: Path = field(default_factory=Path.cwd)

    @property
    def audit_enabled(self) -> bool:
        """Whether auditing is on: ``audit`` is not empty, ``off``, ``none``, ``false`` or ``0``."""
        return self.audit.strip().lower() not in {"", "off", "none", "false", "0"}

    def audit_location(self) -> str:
        """The audit spec with relative paths resolved against the config's directory."""
        from aeon.audit.backends import POSTGRES_SCHEMES

        a = self.audit
        if a == "memory" or not self.audit_enabled or a.startswith(POSTGRES_SCHEMES):
            return a
        prefix = ""
        if a.startswith("sqlite:"):
            prefix, a = "sqlite:", a[len("sqlite:") :]
        p = Path(a)
        return prefix + str(p if p.is_absolute() else self.root / p)

    def audit_key_path(self) -> Path | None:
        """The audit key file, resolved against the config's directory, or ``None``."""
        if not self.audit_key_file:
            return None
        p = Path(self.audit_key_file).expanduser()
        return p if p.is_absolute() else self.root / p

    def to_dict(self) -> dict[str, Any]:
        """Return the settings as a plain dict, with ``root`` as a string."""
        return {
            "mode": self.mode,
            "audit": self.audit,
            "fsync": self.fsync,
            "audit_key_file": self.audit_key_file,
            "audit_require_key": self.audit_require_key,
            "audit_protect_key": self.audit_protect_key,
            "include_args": self.include_args,
            "axioms": list(self.axioms),
            "budget": dict(self.budget),
            "environment": self.environment,
            "max_blast_radius": self.max_blast_radius,
            "runtime": dict(self.runtime),
            "source": self.source,
            "root": str(self.root),
        }


class ConfigError(ValueError):
    """The configuration file or an ``AEON_*`` variable is invalid."""

    pass


def find_config(start: Path | None = None) -> Path | None:
    """Locate the config file, or return ``None`` if there is none.

    Uses ``AEON_CONFIG`` if set. Otherwise walks up from ``start`` (default: the working
    directory) to the repository root, looking for ``aeon.toml``, ``.aeon.toml`` or a
    ``pyproject.toml`` with a ``[tool.aeon]`` table.
    """
    explicit = os.environ.get("AEON_CONFIG")
    if explicit:
        return Path(explicit)
    here = (start or Path.cwd()).resolve()
    for d in (here, *here.parents):
        for name in CONFIG_NAMES:
            if (d / name).is_file():
                return d / name
        pp = d / "pyproject.toml"
        if pp.is_file():
            try:
                if "aeon" in tomllib.loads(pp.read_text("utf-8")).get("tool", {}):
                    return pp
            except (tomllib.TOMLDecodeError, OSError):
                pass
        if (d / ".git").exists():
            break
    return None


def load_config(path: Path | None = None) -> Config:
    """Load config from ``path`` (or discover it), then apply ``AEON_*`` overrides."""
    cfg = Config()
    src = path or find_config()
    if src is not None:
        try:
            raw = tomllib.loads(Path(src).read_text("utf-8"))
        except FileNotFoundError:
            raise ConfigError(f"config file not found: {src}") from None
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{src}: invalid TOML: {exc}") from None
        if Path(src).name == "pyproject.toml":
            section = raw.get("tool", {}).get("aeon")
            outside = ["aeon"] if "aeon" in raw else []
        else:
            section = raw.get("aeon", raw)
            beside = set(raw) - {"aeon"} if section is not raw else set()
            outside = sorted(k for k in beside if k in _OURS or k.lower().startswith("aeon"))
        if outside:
            where = "[tool.aeon]" if Path(src).name == "pyproject.toml" else "[aeon]"
            raise ConfigError(f"{src}: no effect outside {where}: {', '.join(outside)}")
        _apply(cfg, section or {}, str(src))
        cfg.source = str(src)
        cfg.root = Path(src).resolve().parent
    _apply_env(cfg, os.environ)
    try:
        Mode.parse(cfg.mode)  # validate early
    except ValueError as exc:
        raise ConfigError(f"{cfg.source or 'AEON_MODE'}: {exc}") from None
    return cfg


def _apply_env(cfg: Config, env: Mapping[str, str]) -> None:
    if "AEON_MODE" in env:
        cfg.mode = env["AEON_MODE"]
    if "AEON_AUDIT" in env:
        cfg.audit = env["AEON_AUDIT"]
    if env.get("AEON_AUDIT_KEY_FILE"):  # relative to the working directory, like any env path
        cfg.audit_key_file = str(Path(env["AEON_AUDIT_KEY_FILE"]).expanduser().resolve())
    if "AEON_ENVIRONMENT" in env:
        cfg.environment = env["AEON_ENVIRONMENT"]
    if "AEON_MAX_BLAST_RADIUS" in env:
        cfg.max_blast_radius = env["AEON_MAX_BLAST_RADIUS"]
    if "AEON_AXIOMS" in env:
        cfg.axioms = [p for p in env["AEON_AXIOMS"].split(os.pathsep) if p]


_KEYS = {"mode", "include_args", "axioms", "audit", "budget", "chaos", "runtime"}
_AUDIT_KEYS = {"path", "fsync", "key_file", "require_key", "protect_key"}
_CHAOS_KEYS = {"environment", "max_blast_radius"}
# settings refused beside the [aeon] table; "path" and "environment" may belong to another tool
_OURS = (_KEYS | _AUDIT_KEYS | _CHAOS_KEYS) - {"path", "environment"}


def _table(section: Mapping[str, Any], name: str, src: str) -> Mapping[str, Any]:
    value = section.get(name, {})
    if not isinstance(value, Mapping):
        raise ConfigError(f"{src}: [aeon.{name}] must be a table")
    return value


def _known(table: Mapping[str, Any], known: set[str], where: str, src: str) -> None:
    unknown = set(table) - known
    if unknown:
        raise ConfigError(f"{src}: unknown keys in [{where}]: {', '.join(sorted(unknown))}")


def _flag(table: Mapping[str, Any], key: str, default: bool, src: str) -> bool:
    """A true/false setting. ``"false"`` is refused: as text it would count as true."""
    value = table.get(key, default)
    if value not in (0, 1):  # False == 0 and True == 1
        raise ConfigError(f"{src}: {key} must be true or false, not {value!r}")
    return bool(value)


def _apply_audit(cfg: Config, section: Mapping[str, Any], src: str) -> None:
    audit = section.get("audit")
    if isinstance(audit, str):
        cfg.audit = audit
        return
    if isinstance(audit, bool):  # true keeps the default location
        cfg.audit = cfg.audit if audit else "off"
        return
    audit = _table(section, "audit", src)
    _known(audit, _AUDIT_KEYS, "aeon.audit", src)
    cfg.audit = str(audit.get("path", cfg.audit))
    cfg.fsync = _flag(audit, "fsync", cfg.fsync, src)
    if audit.get("key_file"):
        cfg.audit_key_file = str(audit["key_file"])
    cfg.audit_require_key = _flag(audit, "require_key", cfg.audit_require_key, src)
    cfg.audit_protect_key = _flag(audit, "protect_key", cfg.audit_protect_key, src)


def _apply(cfg: Config, section: Mapping[str, Any], src: str) -> None:
    _known(section, _KEYS, "aeon", src)
    if "mode" in section:
        cfg.mode = str(section["mode"])
    cfg.include_args = _flag(section, "include_args", cfg.include_args, src)
    if "axioms" in section:
        ax = section["axioms"]
        cfg.axioms = [ax] if isinstance(ax, str) else [str(a) for a in ax]
    _apply_audit(cfg, section, src)
    cfg.budget = dict(_table(section, "budget", src))
    chaos = _table(section, "chaos", src)
    _known(chaos, _CHAOS_KEYS, "aeon.chaos", src)
    cfg.environment = str(chaos.get("environment", cfg.environment))
    cfg.max_blast_radius = str(chaos.get("max_blast_radius", cfg.max_blast_radius))
    cfg.runtime = dict(_table(section, "runtime", src))


def load_axiom_file(path: str | os.PathLike[str]) -> list[AxiomSpec]:
    """Import a Python file and return the axioms it declares, without registering them."""
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"axiom file not found: {p}")
    with capture() as reg:
        mod_name = f"_aeon_axioms_{abs(hash(str(p.resolve())))}"
        spec = importlib.util.spec_from_file_location(mod_name, p)
        if spec is None or spec.loader is None:
            raise ConfigError(f"cannot import {p}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            raise ConfigError(f"{p}: error while importing axioms: {exc!r}") from exc
        # factory specs (aeon.axioms.builtin) assigned at module level count too
        for value in vars(module).values():
            if isinstance(value, AxiomSpec):
                reg._keep(value)
    specs = reg.snapshot()
    _warn_about_ignored(p, vars(module).values(), specs)
    return [replace(s, origin=f"{p.resolve()}:{s.name}") for s in specs]


def _warn_about_ignored(path: Path, values: Iterable[Any], loaded: Iterable[AxiomSpec]) -> None:
    """Say so when a file holds rules in a list, which are not loaded, or no rules at all."""
    held: list[Any] = []
    for value in values:
        if isinstance(value, (list, tuple, set, frozenset)):
            held.extend(value)
        elif isinstance(value, dict):
            held.extend(value.values())
    rules = [v for v in held if isinstance(v, AxiomSpec)]
    ignored = [r.name for r in rules if not any(_same_rule(s, r) for s in loaded)]
    if ignored:
        logger.warning(
            "%s: rules inside a list, tuple, set or dict are not loaded, give each its own "
            "variable: %s",
            path,
            ", ".join(ignored),
        )
    elif not loaded:
        logger.warning("%s: no rules found in this axiom file", path)


def _protect_key(cfg: Config, registry: AxiomRegistry) -> None:
    """Add the rule that blocks any action naming the audit key file."""
    from aeon.axioms.builtin import protect_paths

    key_path = cfg.audit_key_path()
    if key_path is None:
        raise ConfigError("[aeon.audit] protect_key = true needs a key_file to protect")
    rule = protect_paths([key_path], name="protect_audit_key")
    registry.add(replace(rule, origin="aeon.toml:protect_key"))


def build_gate(cfg: Config, *, axioms: AxiomRegistry | None = None) -> Gate:
    """Build a Gate from config: mode, audit log, budget monitor and axiom files."""
    from aeon.audit import AuditLog, load_key
    from aeon.audit.backends import POSTGRES_SCHEMES, BackendError
    from aeon.baseline import Budget, Monitor

    registry = axioms if axioms is not None else AxiomRegistry()
    for f in cfg.axioms:
        p = Path(f)
        for spec in load_axiom_file(p if p.is_absolute() else cfg.root / p):
            registry._keep(spec)
    audit = None
    if cfg.audit_enabled:
        key_path = cfg.audit_key_path()
        try:
            key = load_key(key_path) if key_path is not None else None
        except (OSError, ValueError) as exc:
            raise ConfigError(f"audit key file: {exc}") from None
        if cfg.audit_require_key and key is None:
            raise ConfigError(
                "[aeon.audit] require_key = true, but no key_file (or AEON_AUDIT_KEY_FILE) is set"
            )
        location = cfg.audit_location()
        try:
            audit = AuditLog(
                location,
                # each batch costs several round trips to a server, so send fewer, larger ones
                batch=2048 if location.startswith(POSTGRES_SCHEMES) else 256,
                fsync=cfg.fsync,
                key=key,
                require_key=cfg.audit_require_key,
            )
        except BackendError as exc:
            raise ConfigError(f"[aeon.audit] path: {exc}") from None
        atexit.register(audit.close)
    if cfg.audit_protect_key:
        _protect_key(cfg, registry)
    monitor = Monitor(Budget.from_mapping(cfg.budget)) if cfg.budget else Monitor()
    return Gate(
        registry, mode=cfg.mode, audit=audit, monitor=monitor, include_args=cfg.include_args
    )
