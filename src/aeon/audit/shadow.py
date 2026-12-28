"""Shadow report: what the gate would have stopped, read back from the audit log.

In shadow mode the gate decides every action but lets it run. This module reads the decision
records of an audit log and answers two questions for someone deciding whether to switch to
enforce: what would have been stopped, and how much of that is known noise.

Only the audit log is read. Nothing is re-decided, so the report shows the verdicts the gate
reached at the time, with the policy it had then.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from aeon._util import show_text

__all__ = ["NoiseRule", "load_noise", "render_shadow_markdown", "shadow_report"]

_STOPPING = ("BLOCK", "LIMIT")
_MATCH_KEYS = ("decision_id", "axiom", "agent", "tool", "boundary")


@dataclass(frozen=True)
class NoiseRule:
    """A decision someone already reviewed and judged a false positive.

    Every field that is set must match; unset fields match anything. A rule with no field set
    is rejected by :func:`load_noise`, because it would mark every decision as noise.

    Args:
        decision_id: One decision, by id.
        axiom: A finding of this axiom at the decision's verdict level. When several axioms
            stopped a decision, it is noise only if every one of them is covered by a rule.
        agent: The agent that asked.
        tool: The tool it asked for.
        boundary: The trust boundary recorded with the decision (``local``, ``mcp``, ...).
        reason: Why it is noise, copied into the report.
    """

    decision_id: str | None = None
    axiom: str | None = None
    agent: str | None = None
    tool: str | None = None
    boundary: str | None = None
    reason: str = ""

    def matches(self, d: Mapping[str, Any]) -> bool:
        """Whether decision data ``d`` (the ``data`` of a decision record) matches the rule."""
        if self.decision_id is not None and d.get("decision_id") != self.decision_id:
            return False
        if self.agent is not None and d.get("agent") != self.agent:
            return False
        if self.tool is not None and d.get("tool") != self.tool:
            return False
        if self.boundary is not None and d.get("boundary", "local") != self.boundary:
            return False
        return self.axiom is None or self.axiom in _stopping_axioms(d)


def load_noise(items: Iterable[Mapping[str, Any]]) -> list[NoiseRule]:
    """Build noise rules from plain mappings, such as the entries of a JSON file.

    Raises:
        ValueError: An entry is not a mapping, has an unknown key, a non-string value, or no
            matching key at all.
    """
    rules = []
    for i, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ValueError(f"noise entry {i} is not an object")
        unknown = set(item) - {*_MATCH_KEYS, "reason"}
        if unknown:
            raise ValueError(f"noise entry {i} has unknown keys: {sorted(unknown)}")
        if not any(item.get(k) is not None for k in _MATCH_KEYS):
            raise ValueError(
                f"noise entry {i} matches everything; set at least one of {_MATCH_KEYS}"
            )
        for k, v in item.items():
            if v is not None and not isinstance(v, str):
                raise ValueError(f"noise entry {i}: {k!r} must be a string")
            if v == "" and k in _MATCH_KEYS:
                raise ValueError(f"noise entry {i}: {k!r} is empty and would match nothing")
        rules.append(NoiseRule(**{k: v for k, v in item.items() if v is not None}))
    return rules


def _stopping_axioms(d: Mapping[str, Any]) -> list[str]:
    """Axioms whose findings set the decision's verdict (the ones that would stop it)."""
    verdict = d.get("verdict")
    out = []
    for f in d.get("findings") or []:
        if isinstance(f, Mapping) and f.get("level") == verdict and f.get("axiom"):
            out.append(str(f["axiom"]))
    return out


def _noise_reason(d: Mapping[str, Any], rules: Sequence[NoiseRule]) -> str | None:
    """The reason a decision is known noise, or ``None`` if it is not.

    A rule without ``axiom`` covers the whole decision. Rules with ``axiom`` cover only that
    axiom, so a decision stopped by two axioms is noise only when both are covered: marking
    one noisy rule must not hide another rule that would also have stopped the action.
    """
    stopping = set(_stopping_axioms(d))
    covered: set[str] = set()
    reasons: list[str] = []
    for r in rules:
        if not r.matches(d):
            continue
        if r.axiom is None:
            return r.reason
        covered.add(r.axiom)
        if r.reason and r.reason not in reasons:
            reasons.append(r.reason)
    if stopping and stopping <= covered:
        return "; ".join(reasons)
    return None


def _would(d: Mapping[str, Any]) -> str | None:
    """``block``, ``pause`` or ``None``: what enforce mode would have done with this decision."""
    verdict = d.get("verdict")
    if verdict == "BLOCK":
        return "block"
    if verdict == "LIMIT" and not d.get("approved"):
        return "pause"
    return None


def shadow_report(
    records: Iterable[Mapping[str, Any]],
    *,
    noise: Sequence[NoiseRule] = (),
    max_items: int = 200,
) -> dict[str, Any]:
    """Summarise what the gate would have stopped in the shadow decisions of an audit log.

    A shadow decision is a ``decision`` record with ``enforced`` false. Enforce mode would have
    stopped it when its verdict is BLOCK (``block``), or LIMIT without approval (``pause``: it
    waits for a human, and runs only if approved). ALERT decisions run in both modes and are
    only counted. Decisions that were enforced (enforce mode, or a kill-switch) are counted
    apart: they were stopped for real, not in simulation.

    Args:
        records: Audit records in log order, as yielded by :func:`aeon.audit.read`.
        noise: Rules marking decisions already judged to be false positives.
        max_items: How many stopped decisions to list one by one (the counts cover all).

    Returns:
        A JSON-ready dict: ``totals``, ``by_axiom``, ``by_agent``, ``by_tool``, ``by_boundary``
        and ``items`` (one per stopped decision, with ``seq`` and ``decision_id`` pointing back
        to the record).
    """
    totals: Counter[str] = Counter()
    by_axiom: dict[str, Counter[str]] = {}
    by_agent: dict[str, Counter[str]] = {}
    by_tool: dict[str, Counter[str]] = {}
    by_boundary: dict[str, Counter[str]] = {}
    items: list[dict[str, Any]] = []
    first_ts = last_ts = None
    for rec in records:
        if rec.get("type") != "decision" or not isinstance(rec.get("data"), Mapping):
            continue
        d: Mapping[str, Any] = rec["data"]
        totals["decisions"] += 1
        if d.get("enforced"):
            totals["enforced"] += 1
            if not d.get("allowed"):
                totals["enforced_denied"] += 1
            continue
        totals["shadow"] += 1
        first_ts = first_ts or rec.get("ts")
        last_ts = rec.get("ts") or last_ts
        if d.get("verdict") == "ALERT":
            totals["alert"] += 1
        would = _would(d)
        if would is None:
            continue
        noise_reason = _noise_reason(d, noise)
        is_noise = noise_reason is not None
        totals[would] += 1
        totals["stopped"] += 1
        totals["noise"] += is_noise
        key = "noise" if is_noise else "stopped"
        axioms = _stopping_axioms(d) or ["(none recorded)"]
        for ax in dict.fromkeys(axioms):
            by_axiom.setdefault(ax, Counter())[key] += 1
        by_agent.setdefault(str(d.get("agent", "?")), Counter())[key] += 1
        by_tool.setdefault(str(d.get("tool", "?")), Counter())[key] += 1
        by_boundary.setdefault(str(d.get("boundary", "local")), Counter())[key] += 1
        if len(items) < max_items:
            items.append(
                {
                    "seq": rec.get("seq"),
                    "ts": rec.get("ts"),
                    "decision_id": d.get("decision_id"),
                    "agent": d.get("agent"),
                    "tool": d.get("tool"),
                    "boundary": d.get("boundary", "local"),
                    "verdict": d.get("verdict"),
                    "would": would,
                    "axioms": axioms,
                    "reasons": [
                        str(f.get("reason", ""))
                        for f in d.get("findings") or []
                        if isinstance(f, Mapping) and f.get("level") == d.get("verdict")
                    ],
                    "noise": is_noise,
                    "noise_reason": noise_reason or None,
                }
            )

    def table(t: dict[str, Counter[str]]) -> list[dict[str, Any]]:
        rows = [
            {"name": k, "stopped": c["stopped"] + c["noise"], "noise": c["noise"]}
            for k, c in t.items()
        ]
        return sorted(rows, key=lambda r: (-r["stopped"], r["name"]))

    keys = ("decisions", "shadow", "stopped", "block", "pause", "noise", "alert")
    return {
        "schema": "aeon.shadow_report/1",
        "first_ts": first_ts,
        "last_ts": last_ts,
        "totals": {
            **{k: totals[k] for k in keys},
            "enforced": totals["enforced"],
            "enforced_denied": totals["enforced_denied"],
        },
        "by_axiom": table(by_axiom),
        "by_agent": table(by_agent),
        "by_tool": table(by_tool),
        "by_boundary": table(by_boundary),
        "items": items,
        "items_truncated": totals["stopped"] > len(items),
    }


_MD_ESCAPE = str.maketrans({c: "\\" + c for c in "\\|`*_[]<>"})


def _md(s: Any) -> str:
    """Escape a value for a Markdown table cell: one line, no markup, no HTML."""
    return show_text(" ".join(str(s).split())).translate(_MD_ESCAPE)


def _code(s: Any) -> str:
    """A value in a code span, or ``-`` when it is missing."""
    if s is None or s == "":
        return "-"
    return "`" + show_text(" ".join(str(s).split())).replace("`", "'") + "`"


def render_shadow_markdown(report: Mapping[str, Any], *, source: str | None = None) -> str:
    """Render a :func:`shadow_report` as a Markdown document someone can read without the CLI."""
    t = report["totals"]
    real = t["stopped"] - t["noise"]
    lines = [
        "# Shadow report",
        "",
        *([f"- Audit log: {_code(source)}"] if source else []),
        f"- Period: {_md(report['first_ts'] or 'n/a')} to {_md(report['last_ts'] or 'n/a')}",
        f"- Integrity: {_md(report.get('integrity', 'not checked'))}",
        "",
        "## Summary",
        "",
        "| | Decisions |",
        "|---|---|",
        f"| Evaluated in shadow mode | {t['shadow']} |",
        f"| Would have been stopped in enforce mode | {t['stopped']} |",
        f"| ... blocked (BLOCK) | {t['block']} |",
        f"| ... paused for approval (LIMIT, not approved) | {t['pause']} |",
        f"| ... of the stopped, marked as known noise | {t['noise']} |",
        f"| ... of the stopped, not marked | {real} |",
        f"| Alerts only (ALERT, run in both modes) | {t['alert']} |",
        f"| Enforced decisions in the same log (not simulated) | {t['enforced']} |",
        "",
        "Known noise is what the noise file says was reviewed and judged a false positive. "
        "The rest has not been reviewed: it is not all true positives.",
        "",
    ]
    for title, key in (
        ("By axiom", "by_axiom"),
        ("By agent", "by_agent"),
        ("By tool", "by_tool"),
        ("By boundary", "by_boundary"),
    ):
        rows = report[key]
        if not rows:
            continue
        lines += [f"## {title}", "", "| Name | Would stop | Known noise |", "|---|---|---|"]
        lines += [f"| {_md(r['name'])} | {r['stopped']} | {r['noise']} |" for r in rows]
        if key == "by_axiom":
            lines += ["", "A decision stopped by two axioms counts once under each of them."]
        lines.append("")
    if report["items"]:
        lines += [
            "## Decisions that would have been stopped",
            "",
            "`seq` and `decision_id` point to the record in the audit log "
            "(`aeon audit chain <decision_id>` shows its delegation path).",
            "",
            "| seq | Time | Agent | Tool | Would | Axioms | Reason | Noise | decision_id |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for it in report["items"]:
            noise = ""
            if it["noise"]:
                noise = f"yes: {it['noise_reason']}" if it["noise_reason"] else "yes"
            lines.append(
                f"| {_md(it['seq'])} | {_md(it['ts'])} | {_md(it['agent'])} | {_md(it['tool'])} | "
                f"{it['would']} | {_md(', '.join(it['axioms']))} | "
                f"{_md('; '.join(it['reasons'])[:200])} | {_md(noise)} | "
                f"{_code(it['decision_id'])} |"
            )
        lines.append("")
    if report["items_truncated"]:
        lines.append(f"Only the first {len(report['items'])} are listed; the counts cover all.")
        lines.append("")
    return "\n".join(lines)
