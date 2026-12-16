"""Rebuild the delegation chain of a decision from the audit log.

Each decision record names the decision that opened its level (``parent_decision_id``)
and carries the hops from the root (``chain``). :func:`trace` follows the parent pointers
up to the root; when a link is not in the records given (another log, a gap), it falls
back to the hops the decision carries and marks them as not found.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

__all__ = ["trace"]


def _step(rec: Mapping[str, Any]) -> dict[str, Any]:
    data = rec.get("data") or {}
    return {
        "seq": rec.get("seq"),
        "decision_id": data.get("decision_id"),
        "action_id": data.get("action_id"),
        "agent": data.get("agent"),
        "tool": data.get("tool"),
        "verdict": data.get("verdict"),
        "allowed": data.get("allowed"),
        "boundary": data.get("boundary", "local"),
        "in_log": True,
    }


def _index(
    records: Iterable[Mapping[str, Any]],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    """Decision records by decision id and by action id (the last one wins)."""
    by_decision: dict[str, Mapping[str, Any]] = {}
    by_action: dict[str, Mapping[str, Any]] = {}
    for rec in records:
        data = rec.get("data")
        if rec.get("type") != "decision" or not isinstance(data, Mapping):
            continue
        if isinstance(data.get("decision_id"), str):
            by_decision[data["decision_id"]] = rec
        if isinstance(data.get("action_id"), str):
            by_action[data["action_id"]] = rec
    return by_decision, by_action


def _from_hops(
    data: Mapping[str, Any],
    by_decision: Mapping[str, Mapping[str, Any]],
    seen: set[Any],
    steps: list[dict[str, Any]],
    missing: list[str],
) -> None:
    """Add the ancestors a decision carries in ``chain``, newest first."""
    for hop in reversed(data.get("chain") or []):
        if not isinstance(hop, Mapping) or hop.get("decision_id") in seen:
            continue
        found = by_decision.get(str(hop.get("decision_id")))
        if found is not None:
            steps.append(_step(found))
        else:
            missing.append(str(hop.get("decision_id")))
            steps.append(
                {
                    "decision_id": hop.get("decision_id"),
                    "agent": hop.get("agent"),
                    "tool": hop.get("tool"),
                    "in_log": False,
                }
            )
        seen.add(hop.get("decision_id"))


def trace(records: Iterable[Mapping[str, Any]], ref: str) -> dict[str, Any] | None:
    """The path from the root of the chain to the decision ``ref``.

    Args:
        records: Audit records, in log order (as :func:`aeon.audit.read` yields them).
        ref: A decision id, or an action id (its last decision is used).

    Returns:
        ``None`` if no decision matches ``ref``. Otherwise a dict with ``chain_id``,
        ``steps`` (root first; a step not found in the records has ``in_log`` false and
        only ``decision_id``, ``agent`` and ``tool``), ``missing`` (decision ids not
        found) and ``complete``. A record written before the chain fields existed is
        treated as a root.
    """
    by_decision, by_action = _index(records)
    start = by_decision.get(ref) or by_action.get(ref)
    if start is None:
        return None

    steps = [_step(start)]
    missing: list[str] = []
    seen: set[Any] = {steps[0]["decision_id"]}
    current = start
    while True:
        data = current.get("data") or {}
        parent_id = data.get("parent_decision_id")
        if not isinstance(parent_id, str) or parent_id in seen:
            break
        parent = by_decision.get(parent_id)
        if parent is None:  # not in these records: fall back to the hops it carries
            _from_hops(data, by_decision, seen, steps, missing)
            if parent_id not in seen:
                missing.append(parent_id)
            break
        steps.append(_step(parent))
        seen.add(parent_id)
        current = parent

    steps.reverse()
    start_data = start.get("data") or {}
    return {
        "chain_id": start_data.get("chain_id") or steps[0].get("decision_id"),
        "steps": steps,
        "missing": missing,
        "complete": not missing,
    }
