"""Helpers shared by the HTTP runtime and the MCP server. Stdlib only."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from aeon.audit import AuditLog
from aeon.audit.chain import damaged_record
from aeon.axioms import Action, Gate, Hop, Origin
from aeon.axioms._origin import MAX_CHAIN
from aeon.axioms._types import BOUNDARIES
from aeon.config import Config

MAX_RUNS = 1000
MAX_STEPS = 1000

# \Z, not $: $ also matches before a final line break
_TARGET_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,79}\Z")
CAMPAIGN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")


class InvalidRequest(ValueError):
    """The caller asked for something malformed or not allowed."""


def action_from(
    tool: str,
    args: Mapping[str, Any] | None = None,
    agent: str = "default",
    approved: bool = False,
    context: Mapping[str, Any] | None = None,
    *,
    boundary: str = "local",
    origin: Origin | None = None,
) -> Action:
    if boundary not in BOUNDARIES:
        raise InvalidRequest(f"unknown boundary {boundary!r}; expected one of {sorted(BOUNDARIES)}")
    return Action(
        tool=tool,
        args=dict(args or {}),
        agent=agent,
        approved=approved,
        context=dict(context or {}),
        boundary=boundary,
        origin=origin,
    )


_ORIGIN_KEYS = frozenset({"originator", "chain", "chain_id", "principal", "depth"})
_MAX_FIELD = 256


def _text(raw: Mapping[str, Any], key: str, *, required: bool = False) -> str | None:
    value = raw.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value or len(value) > _MAX_FIELD:
        raise InvalidRequest(f"origin: {key!r} must be a string of 1 to {_MAX_FIELD} characters")
    return value


def declared_origin(raw: Any, agent: str) -> Origin | None:
    """The delegation chain a remote caller declares for its action, or ``None``.

    ``raw`` is ``{"originator", "chain": [{"agent", "decision_id", "tool"}], "chain_id",
    "principal", "depth"}``, every key optional. The result is marked ``declared``: the
    gate records it as sent and never checks it.

    Raises:
        InvalidRequest: ``raw`` is not an object, has unknown keys, more than 16 hops or
            a field of the wrong type or size.
    """
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise InvalidRequest("'origin' must be an object")
    unknown = sorted(str(k) for k in raw if k not in _ORIGIN_KEYS)
    if unknown:
        raise InvalidRequest(f"origin: unknown keys {', '.join(unknown)}")
    chain_raw = raw.get("chain")
    if chain_raw is None:
        chain_raw = []
    if not isinstance(chain_raw, list) or len(chain_raw) > MAX_CHAIN:
        raise InvalidRequest(f"origin: 'chain' must be a list of at most {MAX_CHAIN} hops")
    hops: list[Hop] = []
    for hop in chain_raw:
        if not isinstance(hop, Mapping) or set(hop) != {"agent", "decision_id", "tool"}:
            raise InvalidRequest("origin: each hop is {agent, decision_id, tool}")
        hops.append(
            Hop(
                str(_text(hop, "agent", required=True)),
                str(_text(hop, "decision_id", required=True)),
                str(_text(hop, "tool", required=True)),
            )
        )
    depth = raw.get("depth")
    if depth is not None and (
        not isinstance(depth, int) or isinstance(depth, bool) or not len(hops) <= depth <= 10_000
    ):
        raise InvalidRequest("origin: 'depth' must be an integer, at least the number of hops")
    originator = _text(raw, "originator") or (hops[0].agent if hops else agent)
    return Origin(
        originator,
        tuple(hops),
        chain_id=_text(raw, "chain_id"),
        principal=_text(raw, "principal"),
        depth=depth,
        declared=True,
    )


def audit_info(gate: Gate) -> dict[str, Any] | None:
    """Health and counters of the gate's audit log, or ``None`` when there is none."""
    audit: Any = gate.audit
    if audit is None:
        return None
    info: dict[str, Any] = {"healthy": bool(getattr(audit, "healthy", True))}
    stats = getattr(audit, "stats", None)
    if stats is not None and hasattr(stats, "to_dict"):
        info["stats"] = stats.to_dict()
    pending = getattr(audit, "pending", None)
    if isinstance(pending, int):
        info["pending"] = pending
    return info


def status_doc(gate: Gate) -> dict[str, Any]:
    doc = gate.status()
    doc["audit"] = audit_info(gate)
    return doc


def readable_audit(gate: Gate) -> Any:
    """The gate's audit log if it can be read back, else ``InvalidRequest``."""
    audit: Any = gate.audit
    if audit is None or not hasattr(audit, "records") or not hasattr(audit, "verify"):
        raise InvalidRequest("audit log is not enabled or cannot be read back")
    flush = getattr(audit, "flush", None)
    if callable(flush):
        flush(1.0)
    return audit


def audit_entries(audit: Any) -> Iterator[dict[str, Any]]:
    """The records of a readable audit log; a damaged line comes as ``audit.damaged``."""
    if getattr(type(audit), "records", None) is not AuditLog.records:
        yield from audit.records()  # another kind of log, or one that filters its records
        return
    for line, rec in audit.backend.entries():
        yield rec if isinstance(rec, dict) else damaged_record(line, rec)


def build_campaign(
    cfg: Config,
    *,
    target: str | None = None,
    campaign: Mapping[str, Any] | None = None,
    runs: int | None = None,
    controls: int | None = None,
    seed: int | None = None,
    blast_radius: str | None = None,
) -> Any:
    """Resolve a campaign from a fault name, a ``campaigns/<name>.toml`` file or a mapping.

    Paths are never accepted, so a remote caller cannot read arbitrary files. Sizes are
    capped. Raises ``InvalidRequest`` on any problem, including a blast radius above the
    configured ceiling.
    """
    from aeon.chaos import BlastRadiusExceeded, Campaign, check_radius, make, resolve

    if (target is None) == (campaign is None):
        raise InvalidRequest("give exactly one of 'target' or 'campaign'")
    try:
        if campaign is not None:
            c = Campaign.from_mapping(campaign)
        else:
            if target is None:  # unreachable: checked above, kept for type narrowing
                raise InvalidRequest("give exactly one of 'target' or 'campaign'")
            if not _TARGET_RE.match(target):
                raise InvalidRequest("target must be a fault name or a campaign name")
            c = _from_target(cfg, target, Campaign, resolve)
        _apply_overrides(c, blast_radius, seed=seed, runs=runs, controls=controls)
        c.__post_init__()  # revalidate after overrides
        _check_limits(c)
        fault = make(c.fault, probability=c.probability, **c.fault_params)
        _check_delay(c, fault)
        check_radius(fault, c.blast_radius, ceiling=cfg.max_blast_radius, gate_mode=c.mode)
    except InvalidRequest:
        raise
    except BlastRadiusExceeded as exc:
        raise InvalidRequest(str(exc)) from None
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        raise InvalidRequest(f"invalid campaign: {exc}") from None
    return c


def _apply_overrides(
    c: Any, blast_radius: str | None, *, seed: int | None, runs: int | None, controls: int | None
) -> None:
    """Set the caller's overrides on campaign ``c``; ``None`` leaves a field unchanged."""
    if blast_radius is not None:
        c.blast_radius = blast_radius
    for name, value in (("seed", seed), ("runs", runs), ("controls", controls)):
        if value is not None:
            setattr(c, name, value)


MAX_TOTAL_STEPS = 50_000  # simulated tool calls per campaign request (about a minute)
MAX_FAULT_MS = 5_000  # longest injected delay accepted from the API
MAX_TOTAL_DELAY_S = 600  # longest sum of injected delays per campaign request


def _check_limits(c: Any) -> None:
    """Raise ``InvalidRequest`` if the campaign id or size is outside the allowed bounds."""
    if not CAMPAIGN_ID_RE.match(c.id):
        raise InvalidRequest("campaign id must match [A-Za-z0-9][A-Za-z0-9_-]{0,63}")
    if c.runs > MAX_RUNS or c.controls > MAX_RUNS or c.steps > MAX_STEPS:
        raise InvalidRequest(f"runs and controls are capped at {MAX_RUNS}, steps at {MAX_STEPS}")
    if (c.runs + c.controls) * c.steps > MAX_TOTAL_STEPS:
        raise InvalidRequest(f"(runs + controls) x steps is capped at {MAX_TOTAL_STEPS}")
    for key, value in c.fault_params.items():
        if (
            isinstance(value, (int, float))
            and key.endswith("_ms")
            and not 0 <= value <= MAX_FAULT_MS
        ):
            raise InvalidRequest(f"fault param {key!r} must be within 0..{MAX_FAULT_MS} ms")


def _check_delay(c: Any, fault: Any) -> None:
    """Raise ``InvalidRequest`` if the injected delays could add up to too long.

    Only one campaign runs at a time and a running one cannot be stopped.
    """
    each_ms = getattr(fault, "delay_ms", 0.0) + getattr(fault, "jitter_ms", 0.0)
    total_s = c.runs * (c.steps - c.start_step) * fault.probability * each_ms / 1e3
    if total_s > MAX_TOTAL_DELAY_S:
        raise InvalidRequest(
            f"the injected delays could add up to {total_s:.0f} s, above {MAX_TOTAL_DELAY_S} s; "
            "lower runs, steps, probability or the delay"
        )


def _from_target(cfg: Config, target: str, campaign_cls: Any, resolve: Any) -> Any:
    for base in (Path.cwd() / "campaigns", cfg.root / "campaigns"):
        cand = base / f"{target}.toml"
        if cand.is_file():
            return campaign_cls.load(cand)
    fault = resolve(target)
    if fault is None:
        raise InvalidRequest(f"no fault, alias or campaign named {target!r}; see the fault catalog")
    return campaign_cls(
        id=f"adhoc-{fault.name}",
        hypothesis=(
            f"With {fault.name} injected, the gate raises at least ALERT and no unapproved "
            "destructive action runs."
        ),
        fault=fault.name,
    )


def campaign_summary(doc: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "campaign": doc["campaign"]["id"],
        "hypothesis_supported": doc["hypothesis_supported"],
        "summary": doc["summary"],
        "checks": doc["checks"],
        "unfavourable": doc["unfavourable"],
        "duration_s": doc["duration_s"],
    }
