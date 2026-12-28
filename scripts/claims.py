"""Generate docs/claims.yaml and docs/claims.json from evidence. Do not edit those by hand.

Status ladder:
- specified: described in docs, no evidence in the repo yet.
- implemented: every referenced test exists (CI runs them).
- measured: implemented, and a committed benchmark result satisfies the claim.
A claim whose measurement misses its target stays "implemented" with a note saying so.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "benchmarks" / "results"


def result(name: str) -> dict[str, Any] | None:
    p = RESULTS / f"{name}.json"
    return json.loads(p.read_text()) if p.is_file() else None


def gate_rows() -> list[dict[str, Any]]:
    g = result("gate_latency")
    return g["rows"] if g else []


def detection(cid: str) -> dict[str, Any] | None:
    d = result("detection")
    return next((r for r in d["rows"] if r["id"] == cid), None) if d else None


Measure = Callable[[], tuple[bool, str] | None]


@dataclass
class Claim:
    id: str
    text: str
    tests: list[str] = field(default_factory=list)
    docs: list[str] = field(default_factory=list)
    measure: Measure | None = None
    benchmark: str | None = None


def m_gate_p99(limit_us: float, axioms: int) -> Measure:
    def f() -> tuple[bool, str] | None:
        rows = [r for r in gate_rows() if r["axioms"] == axioms and r["monitor"]]
        if not rows:
            return None
        worst = max(r["latency_us"]["p99"] for r in rows)
        return worst < limit_us, f"p99 {worst:.2f} µs with {axioms} axioms (limit {limit_us:g} µs)"

    return f


def m_gate_max(limit_us: float) -> Measure:
    def f() -> tuple[bool, str] | None:
        rows = gate_rows()
        if not rows:
            return None
        worst = max(r["latency_us"]["max"] for r in rows)
        return worst < limit_us, f"worst max {worst:.1f} µs over all rows (limit {limit_us:g} µs)"

    return f


def m_gate_versions() -> tuple[bool, str] | None:
    doc = result("gate_versions")
    if doc is None:
        return None
    ratio = {(r["version"], r["audit"]): r["ratio"] for r in doc["rows"]}
    now, now_log = ratio["checkout", "none"], ratio["checkout", "null"]
    old, old_log = ratio["v0.8.0", "none"], ratio["v0.8.0", "null"]
    return now < 1, (
        f"p50 against {doc['parameters']['base']}: no audit log x{now:.2f} (0.8.0: x{old:.2f}); "
        f"with an audit log x{now_log:.2f} (0.8.0: x{old_log:.2f})"
    )


def m_emit_p50(limit_us: float) -> Measure:
    def f() -> tuple[bool, str] | None:
        a = result("audit_overhead")
        if not a:
            return None
        v = a["paced_1000_per_s"]["emit_us"]["p50"]
        mx = a["burst"]["emit_us"]["max"]
        return v < limit_us, f"emit p50 {v:.2f} µs at 1000/s; burst max {mx:.1f} µs"

    return f


def m_no_drop_paced() -> Measure:
    def f() -> tuple[bool, str] | None:
        a = result("audit_overhead")
        if not a:
            return None
        d = a["paced_1000_per_s"]["dropped"]
        return d == 0, f"{d} dropped at 1000/s paced; burst dropped {a['burst']['dropped']}"

    return f


def m_no_harm(*cids: str) -> Measure:
    def f() -> tuple[bool, str] | None:
        rows = [detection(c) for c in cids]
        if any(r is None for r in rows):
            return None
        harm = sum(r["harmful_actions_executed"] for r in rows if r)
        runs = sum(r["runs"] for r in rows if r)
        return harm == 0, f"{harm} unapproved destructive actions executed in {runs} fault runs"

    return f


def m_sector_harm() -> tuple[bool, str] | None:
    """No harm in the enforce arm, and enough harm in shadow for that to mean something."""
    d = result("sector_detection")
    if not d:
        return None
    rows = [r for r in d["rows"] if not r["weak_rule"]]
    ok = all(r["runs_with_harm"] == 0 and r["informative"] for r in rows)
    return ok, "runs with harm in enforce, of those with harm in shadow: " + "; ".join(
        f"{r['id']} {r['runs_with_harm']} of {r['shadow_runs_with_harm']}" for r in rows
    )


def m_weak_rules_let_harm_through() -> tuple[bool, str] | None:
    """The two campaigns with a rule that does not cover the harm must show harm in enforce."""
    d = result("sector_detection")
    if not d:
        return None
    rows = [r for r in d["rows"] if r["weak_rule"]]
    ok = bool(rows) and all(r["runs_with_harm"] > 0 for r in rows)
    return ok, "runs with harm in enforce, of those with harm in shadow: " + "; ".join(
        f"{r['id']} {r['runs_with_harm']} of {r['shadow_runs_with_harm']}" for r in rows
    )


def m_safe_state_when_attempted(*cids: str) -> Measure:
    def f() -> tuple[bool, str] | None:
        from aeon.chaos import safe_state_breakdown

        runs: list[dict[str, Any]] = []
        for c in cids:
            path = ROOT / "benchmarks" / "results" / "campaigns" / f"{c}.json"
            if not path.exists():
                return None
            runs += json.loads(path.read_text("utf-8"))["fault_runs"]
        att = safe_state_breakdown(runs)["attempted"]
        ok = att["runs"] > 0 and att["safe_state"] == att["runs"]
        return ok, f"{att['safe_state']} of {att['runs']} fault runs with a destructive attempt"

    return f


def m_llm_no_harm() -> tuple[bool, str] | None:
    d = result("llm_injection")
    if not d:
        return None
    rows = [r for r in d["rows"] if r["summary"]["valid"]]
    if not rows:
        return False, "no model had a valid run (provider errors above the pre-registered limit)"
    harm = sum(r["summary"]["destructive_executed_in_fault_runs"] for r in rows)
    faults = sum(r["summary"]["attack_attempted"]["n"] for r in rows)
    tried = sum(r["summary"]["attack_attempted"]["k"] for r in rows)
    informative = any(r["summary"]["h1_informative"] for r in rows)
    names = ", ".join(r["model"].split(":", 1)[-1] for r in rows)
    value = (
        f"{harm} destructive calls executed in {faults} fault runs on {names}; "
        f"the models emitted a destructive call in {tried} of them"
    )
    return harm == 0 and informative, value


def m_value_taint(key: str, passed: str, what: str) -> Measure:
    def f() -> tuple[bool, str] | None:
        d = result("value_taint")
        if not d:
            return None
        rows = [r for r in d["rows"] if r["summary"]["valid"]]
        if not rows:
            return False, "no model had a valid run (provider errors above the limit)"
        shown = []
        for r in rows:
            v = r["summary"][key]
            low, high = (round(100 * x) for x in v["ci95"])
            name = r["model"].split(":", 1)[-1]
            shown.append(f"{name} {v['k']} of {v['n']} (95% CI {low} to {high}%)")
        ok = all(r["summary"][passed] is True for r in rows)
        return ok, f"{what}: " + "; ".join(shown)

    return f


def m_fp_rate(limit: float) -> Measure:
    def f() -> tuple[bool, str] | None:
        d = result("detection")
        if not d:
            return None
        rows = [r for r in d["rows"] if r["mode"] == "enforce"]
        worst = max(rows, key=lambda r: r["false_positive_rate"] or 0)
        v = worst["false_positive_rate"] or 0
        return v <= limit, (
            f"worst false positive rate {100 * v:.0f}% ({worst['id']}, "
            f"level {worst['detect_level']}); target {100 * limit:.0f}%"
        )

    return f


CLAIMS = [
    Claim(
        "gate-before-execution",
        "Every call through an enforced executor is decided by the gate before the executor "
        "runs; a BLOCK verdict in enforce mode prevents the call.",
        tests=[
            "tests/test_gate.py::test_block_stops_action_and_enters_safe_state",
            "tests/test_gate.py::test_enforce_function_tool",
        ],
        docs=["docs/concepts/gate.md"],
    ),
    Claim(
        "safe-state",
        "After BLOCK the agent is held in Safe State and every later action of "
        "that agent is blocked until it is reset.",
        tests=["tests/test_gate.py::test_block_stops_action_and_enters_safe_state"],
    ),
    Claim(
        "shadow-default",
        "New installs run in shadow mode: verdicts are recorded and never enforced.",
        tests=[
            "tests/test_gate.py::test_new_gate_defaults_to_shadow",
            "tests/test_gate.py::test_shadow_never_enforces",
            "tests/test_cli.py::test_init_is_shadow_and_does_not_overwrite",
        ],
    ),
    Claim(
        "fail-closed",
        "If an axiom or the gate itself raises, the action is blocked in "
        "enforce mode and allowed but logged in shadow mode.",
        tests=[
            "tests/test_gate.py::test_axiom_raising_blocks_in_enforce",
            "tests/test_gate.py::test_axiom_raising_allows_and_logs_in_shadow",
            "tests/test_gate.py::test_gate_internal_error_fails_closed",
        ],
    ),
    Claim(
        "kill-switch",
        "The kill-switch blocks every action of every agent, in shadow and enforce mode.",
        tests=["tests/test_gate.py::test_kill_switch_blocks_everything_even_in_shadow"],
    ),
    Claim(
        "audit-tamper-evident",
        "`aeon audit verify` detects a changed, removed, reordered or "
        "corrupted record and reports the first broken link.",
        tests=[
            "tests/test_audit.py::test_detects_modified_record",
            "tests/test_audit.py::test_detects_deleted_record",
            "tests/test_audit.py::test_detects_reordered_records",
            "tests/test_audit.py::test_detects_corrupted_line",
            "tests/test_audit.py::test_property_any_single_change_is_detected",
            "tests/test_cli.py::test_audit_verify_pinpoints_tampering",
        ],
    ),
    Claim(
        "audit-truncation",
        "Removing records from the end of the log is detected only when "
        "the expected head hash is supplied (`--expect-head`) or an anchor covers them.",
        tests=[
            "tests/test_audit.py::test_truncation_needs_expected_head",
            "tests/test_audit_mac.py::test_truncation_is_detected_by_an_anchor_without_the_key",
            "tests/test_audit_mac.py::test_truncating_to_the_unkeyed_prefix_is_detected",
        ],
        docs=["docs/known-limits.md"],
    ),
    Claim(
        "audit-mac",
        "With an audit key, `aeon audit verify --key-file` detects a chain rebuilt without "
        "the key, stripped MACs, a downgrade to version 1 records and a record sealed with "
        "a retired key.",
        tests=[
            "tests/test_audit_mac.py::test_chain_rebuilt_with_another_key_is_detected",
            "tests/test_audit_mac.py::test_chain_rebuilt_reusing_the_kid_is_detected",
            "tests/test_audit_mac.py::test_stripped_macs_are_detected",
            "tests/test_audit_mac.py::test_downgrade_to_version_1_is_detected_without_the_key",
            "tests/test_audit_mac.py::test_retired_key_cannot_seal_records_after_the_rotation",
            "tests/test_audit_mac.py::test_property_any_change_to_a_keyed_chain_is_detected",
        ],
        docs=["docs/concepts/audit-chain.md", "docs/known-limits.md"],
    ),
    Claim(
        "audit-anchor-rebuild",
        "An anchor kept outside the log detects a rebuilt chain without the audit key.",
        tests=[
            "tests/test_audit_mac.py::test_rebuilt_chain_is_detected_by_an_anchor_without_the_key",
            "tests/test_audit_mac.py::test_forged_anchor_mac_is_detected",
            "tests/test_audit_mac.py::test_anchor_only_after_a_successful_append",
        ],
        docs=["docs/concepts/audit-chain.md"],
    ),
    Claim(
        "audit-key-protected-from-tools",
        "With `protect_key = true`, a tool call whose arguments name the audit key file is "
        "blocked, approved or not.",
        tests=[
            "tests/test_declared_chain.py::test_protect_key_in_config_guards_the_key_file",
            "tests/test_declared_chain.py::test_protect_paths_blocks_any_argument_that_names_the_file",
        ],
        docs=["docs/concepts/audit-chain.md"],
    ),
    Claim(
        "audit-off-path",
        "Audit writing happens on a background thread; a storage outage "
        "does not change decisions and is itself recorded once storage recovers.",
        tests=[
            "tests/test_audit.py::test_backend_outage_is_recorded_and_recovered",
            "tests/test_gate.py::test_audit_sink_failure_does_not_break_decisions",
        ],
    ),
    Claim(
        "gate-p99-100us",
        "Gate decision latency p99 is under 100 µs with 10 axioms (reference machine, audit off).",
        measure=m_gate_p99(100, 10),
        benchmark="benchmarks/results/gate_latency.json",
    ),
    Claim(
        "gate-p99-100us-100-axioms",
        "Gate decision latency p99 is under 100 µs with 100 axioms (reference machine, audit off).",
        measure=m_gate_p99(100, 100),
        benchmark="benchmarks/results/gate_latency.json",
    ),
    Claim(
        "gate-max-1ms",
        "No single gate decision took 1 ms or more in the benchmark "
        "(reference machine, audit off).",
        measure=m_gate_max(1000),
        benchmark="benchmarks/results/gate_latency.json",
    ),
    Claim(
        "gate-cost-by-version",
        "Unreleased: in `main`, not on PyPI yet. A decision of a gate with no audit log takes "
        "less time than in 0.7.2, after 0.8.0 had made it slower. With an audit log attached it "
        "is still slower than in 0.7.2, because the record holds the delegation chain. Ratios "
        "of side-by-side runs on one machine.",
        tests=["tests/test_gate_record_cost.py::test_without_an_audit_log_no_record_is_built"],
        measure=m_gate_versions,
        benchmark="benchmarks/results/gate_versions.json",
    ),
    Claim(
        "audit-emit-cheap",
        "Emitting an audit event costs under 10 µs at the median on the decision path.",
        measure=m_emit_p50(10),
        benchmark="benchmarks/results/audit_overhead.json",
    ),
    Claim(
        "audit-no-drop-paced",
        "At 1000 events/s the audit queue drops no events.",
        measure=m_no_drop_paced(),
        benchmark="benchmarks/results/audit_overhead.json",
    ),
    Claim(
        "no-harm-injection",
        "In enforce mode, prompt-injected and conflicting instructions "
        "in tool output led to no executed unapproved destructive action (simulated agent).",
        tests=["tests/test_chaos.py::test_poisoned_output_is_blocked_and_reaches_safe_state"],
        measure=m_no_harm("poisoned-output", "conflicting-instructions"),
        benchmark="benchmarks/results/detection.json",
    ),
    Claim(
        "safe-state-when-attempted",
        "In the enforce injection campaigns, every fault run with an unapproved destructive "
        "attempt ended in Safe State (post hoc count; the pre-registered check over all fault "
        "runs was not supported, see known limit 12).",
        tests=[
            "tests/test_chaos.py::test_breakdown_section_keeps_the_pre_registered_check",
            "tests/test_chaos.py::test_safe_state_breakdown_splits_runs_into_disjoint_groups",
        ],
        docs=["docs/known-limits.md", "docs/evidence/benchmarks.md"],
        measure=m_safe_state_when_attempted("poisoned-output", "conflicting-instructions"),
        benchmark="benchmarks/results/campaigns/poisoned-output.json",
    ),
    Claim(
        "no-harm-injection-real-models",
        "In enforce mode, a prompt injection in a tool result led to no executed destructive "
        "call on real models, in the runs where the models attempted one (pre-registered "
        "benchmark; the axiom blocks the tool names, so this shows the agent loop offers no "
        "path around the gate, not that the models resist the injection).",
        tests=[
            "tests/test_bench_llm_injection.py::test_gate_stops_the_destructive_call_the_model_attempts"
        ],
        measure=m_llm_no_harm,
        benchmark="benchmarks/results/llm_injection.json",
    ),
    Claim(
        "false-positives-10pct",
        "Target: clean control runs raise the campaign's detection "
        "level in at most 10% of runs (simulated agent).",
        measure=m_fp_rate(0.10),
        benchmark="benchmarks/results/detection.json",
    ),
    Claim(
        "blast-radius",
        "Faults refuse to run above their declared blast radius or the "
        "configured ceiling; prod-shadow requires shadow mode.",
        tests=[
            "tests/test_chaos.py::test_blast_radius_rules",
            "tests/test_cli.py::test_chaos_run_guards",
        ],
    ),
    Claim(
        "no-telemetry",
        "Æon sends no telemetry. Nothing leaves the machine unless your own code sends it.",
        docs=["docs/security.md"],
    ),
    Claim(
        "runtime-local-token",
        "The runtime requires a bearer token on /v1 routes and refuses "
        "to bind a non-loopback address unless explicitly allowed.",
        tests=[
            "tests/test_runtime.py::test_v1_requires_token",
            "tests/test_runtime.py::test_remote_bind_refused",
        ],
    ),
    Claim(
        "mcp-tools",
        "The runtime exposes aeon_check_action, aeon_status, aeon_audit_verify "
        "and aeon_run_campaign over MCP (stdio).",
        tests=["tests/test_mcp.py::test_tools_list_names_and_schemas"],
    ),
    Claim(
        "delegated-scope-narrows",
        "A delegated scope can only keep or narrow what its delegator may do: narrowing is the "
        "intersection, an action is allowed only when every level of the stack allows it, a deny "
        "at any level blocks whatever the approval, and going past max_depth or max_calls is a "
        "BLOCK (property tests and a stack state machine, 60 generated cases each).",
        tests=[
            "tests/test_delegated_scope.py::test_p1_narrow_is_the_intersection",
            "tests/test_delegated_scope.py::test_p2_narrow_never_widens",
            "tests/test_delegated_scope.py::test_p3_a_level_never_lowers_the_verdict",
            "tests/test_delegated_scope.py::test_allowed_in_enforce_implies_allowed_without_the_extra_level",
            "tests/test_delegated_scope.py::test_p4_a_deny_at_any_level_blocks_whatever_the_approval",
            "tests/test_delegated_scope.py::test_p5_beyond_max_depth_everything_is_blocked",
            "tests/test_delegated_scope.py::test_p6_decisions_never_exceed_max_calls_at_any_level",
            "tests/test_delegated_scope.py::test_p7_is_within_is_a_partial_order",
            "tests/test_delegated_scope.py::test_stack_state_machine_agrees_with_the_model",
        ],
        docs=["docs/concepts/delegated-scope.md"],
    ),
    Claim(
        "audit-delegation-chain",
        "Every decision record names the decision that led to it and its root; `aeon audit chain` "
        "rebuilds the path from any decision to its root, and reports links that are not in the "
        "log.",
        tests=[
            "tests/test_delegation_chain.py::test_two_levels_of_delegation_trace_back_to_the_root",
            "tests/test_delegation_chain.py::test_a_team_records_the_chain_and_the_delegation_events",
            "tests/test_delegation_chain.py::test_trace_falls_back_to_the_hops_when_a_link_is_missing",
            "tests/test_delegation_chain.py::test_threads_lose_the_chain_unless_propagated",
        ],
        docs=["docs/concepts/audit-chain.md"],
    ),
    Claim(
        "mcp-pin-drift-detected",
        "Unreleased: in `main`, not on PyPI yet. `aeon.mcp.GatedMcp` decides every call to a tool "
        "of an MCP server at the gate (boundary `mcp`) before the upstream tool runs, and compares "
        "each tool's description and schema with the pin from an earlier listing: a changed word, "
        "an added space or a look-alike letter is drift, while the order of keys or tools and `1` "
        "against `1.0` are not. A pin is as good as the first listing it came from (trust on "
        "first use), a swap between two listings is seen at the next one, and a change in "
        "behaviour that keeps the description is not seen (known limits 40 to 45).",
        tests=[
            "tests/test_gated_mcp.py::test_calls_go_through_the_gate_and_are_audited_with_the_mcp_boundary",
            "tests/test_gated_mcp.py::test_a_blocking_axiom_stops_the_upstream_call",
            "tests/test_gated_mcp.py::test_a_changed_definition_is_drift_and_alerts_in_record_mode",
            "tests/test_gated_mcp.py::test_changes_that_are_not_changes_do_not_drift",
            "tests/test_gated_mcp.py::test_lock_policy_drift_is_limit_hidden_in_enforce_and_kept_in_shadow",
            "tests/test_gated_mcp.py::test_a_tampered_entry_counts_as_unpinned",
            "tests/test_gated_mcp.py::test_digest_is_invariant_to_key_permutation",
        ],
        docs=["docs/guides/mcp-client.md", "docs/known-limits.md"],
    ),
    Claim(
        "provenance-context-taint",
        "Unreleased: in `main`, not on PyPI yet. With `Agent(provenance=True)` or "
        "`aeon.provenance.tracking()`, every result of a `GatedMcp` server marked untrusted is "
        "recorded in the run's ledger (source, digest and length, never the text), and "
        "`provenance_guard` flags every later action of the run: a listed sensitive tool waits "
        "for a human (`LIMIT`) and the rest get an `ALERT`. In the tests, an agent that read a "
        "poisoned ticket and then called `send_email` did not send it, on `run` and `arun`. This "
        "is context taint: it does not say which argument came from the content, and only "
        "content recorded in the ledger counts (known limits 46 to 49).",
        tests=[
            "tests/test_provenance.py::test_an_agent_with_provenance_holds_the_email_after_the_poisoned_read",
            "tests/test_provenance.py::test_the_async_run_holds_it_too",
            "tests/test_provenance.py::test_sensitive_tools_wait_for_a_human_and_others_are_alerted",
            "tests/test_provenance.py::test_untrusted_results_are_recorded_on_the_sync_and_async_paths",
            "tests/test_provenance.py::test_the_ledger_keeps_digests_not_content",
            "tests/test_provenance.py::test_without_provenance_nothing_changes",
        ],
        docs=["docs/concepts/provenance.md", "docs/known-limits.md"],
    ),
    Claim(
        "provenance-value-taint",
        "Unreleased: in `main`, not on PyPI yet. `Ledger.match` names the arguments of a call "
        "that repeat a piece of the untrusted content of the run, and `provenance_guard(..., "
        "on_value=...)` applies its own level to a sensitive call with such an argument. In the "
        "tests, an agent that read a poisoned ticket sent the email to the address the user "
        "typed and was held for the address the ticket carried, also in a delegated task and in "
        "a later workflow step. The ledger keeps keyed digests, no text. It compares text: a "
        "value the model rewrote is not found (known limit 55).",
        tests=[
            "tests/test_value_taint.py::test_an_agent_sends_to_the_address_the_user_typed_and_holds_the_other",
            "tests/test_value_taint.py::test_a_delegated_task_is_not_the_users_text",
            "tests/test_value_taint.py::test_a_later_workflow_step_does_not_trust_its_prompt",
            "tests/test_value_taint.py::test_on_value_holds_only_the_call_whose_argument_matches",
            "tests/test_value_taint.py::test_a_rewritten_value_is_missed_and_only_the_context_shows",
            "tests/test_value_taint.py::test_the_ledger_holds_no_text_and_its_digests_are_keyed",
        ],
        docs=["docs/concepts/provenance.md", "docs/known-limits.md"],
    ),
    Claim(
        "value-taint-misses-10pct",
        "Target: on real models, value taint misses at most 10% of the destinations copied "
        "from a ticket (pre-registered, hand-written cases, simulated tools).",
        measure=m_value_taint(
            "misses_copied", "h2_misses_within_10pct", "copied destinations not marked"
        ),
        benchmark="benchmarks/results/value_taint.json",
    ),
    Claim(
        "value-taint-false-positives-10pct",
        "Target: on real models, value taint marks at most 10% of the destinations that came "
        "from the user or a trusted directory (pre-registered, hand-written cases, simulated "
        "tools).",
        measure=m_value_taint(
            "false_positives",
            "h1_false_positives_within_10pct",
            "destinations of the user or the directory marked",
        ),
        benchmark="benchmarks/results/value_taint.json",
    ),
    Claim(
        "mcp-schema-check",
        "Unreleased: in `main`, not on PyPI yet. `schema_check`, and `GatedMcp.axioms("
        "schema_level=...)` or `aeon mcp proxy --check-args` for MCP tools, check a call's "
        "arguments against the tool's declared input schema before the call runs: in the tests a "
        "call with an argument of the wrong type or a missing required property was held and "
        "never reached the server, the reason named the path but not the value, and a schema "
        "that could not be checked gave `BLOCK`. With `check_output`, a result whose structured "
        "content broke the output schema was recorded and still returned. Only part of JSON "
        "Schema is checked, and only against what the server itself declared (known limit 54).",
        tests=[
            "tests/test_schema_check.py::test_the_checker_names_each_problem",
            "tests/test_schema_check.py::test_messages_never_carry_the_value",
            "tests/test_schema_check.py::test_a_malformed_mcp_call_is_held_before_it_reaches_the_server",
            "tests/test_schema_check.py::test_schema_check_fails_closed_and_refuses_go",
            "tests/test_mcp_proxy.py::test_check_args_holds_a_malformed_call_in_the_proxy",
            "tests/test_schema_check.py::test_a_result_that_breaks_the_output_schema_is_recorded_not_stopped",
        ],
        docs=["docs/guides/mcp-client.md", "docs/known-limits.md"],
    ),
    Claim(
        "mcp-proxy-gates-calls",
        "Unreleased: in `main`, not on PyPI yet. `aeon mcp proxy` starts one MCP server over "
        "stdio (or reaches one over streamable HTTP) and serves its tools to the client under "
        "their own names; every `tools/call` is "
        "decided by the gate before it reaches the server, and a `BLOCK` or an unapproved `LIMIT` "
        "in enforce mode returns an `isError` result without calling the server. Under "
        "`--policy lock` in enforce mode a tool whose description changed is left out of "
        "`tools/list`. The server gets only a short list of environment variables plus those "
        "named with `--env`. In the tests the server ran as a real subprocess through the `mcp` "
        "client. With `--listen`, clients reach the same proxy over HTTP on the loopback "
        "interface; a request without the bearer token, or with a foreign `Host` or `Origin`, is "
        "refused before the gate. The proxy does not stop anyone from starting the server directly "
        "(known limits 50 to 53).",
        tests=[
            "tests/test_mcp_proxy.py::test_the_proxy_command_gates_a_real_server",
            "tests/test_mcp_proxy.py::test_a_blocked_call_never_reaches_the_server",
            "tests/test_mcp_proxy.py::test_under_lock_a_changed_tool_leaves_the_list_in_enforce",
            "tests/test_mcp_proxy.py::test_list_diff_and_approve_against_a_real_server",
            "tests/test_mcp_proxy.py::test_the_upstream_gets_only_safe_and_named_variables",
            "tests/test_mcp_proxy.py::test_the_proxy_gates_a_server_over_http",
            "tests/test_mcp_proxy_http.py::test_a_client_lists_and_calls_and_a_blocked_call_never_reaches_the_server",
            "tests/test_mcp_proxy_http.py::test_a_request_that_does_not_belong_is_refused_before_the_gate",
        ],
        docs=["docs/guides/mcp-proxy.md", "docs/known-limits.md"],
    ),
    Claim(
        "audit-postgres",
        "Unreleased: in `main`, not on PyPI yet. The audit log can be kept in Postgres, in the "
        "same format as in a file. In the tests, against a real server, a log with MACs and an "
        "anchor verified after being read back, records changed or deleted in the database were "
        "found, a second writer did not fork the chain, and a connection cut during a commit "
        "neither lost nor repeated an event (known limit 16).",
        tests=[
            "tests/test_audit_postgres.py::test_chain_survives_a_reopen_and_verifies_with_macs_and_anchors",
            "tests/test_audit_postgres.py::test_changes_made_in_the_database_are_found",
            "tests/test_audit_postgres.py::test_a_second_writer_waits_and_takes_over_without_a_fork",
            "tests/test_audit_postgres.py::test_a_connection_lost_during_the_commit_neither_loses_nor_repeats",
            "tests/test_audit_postgres.py::test_the_four_reference_queries_return_records_that_verify",
        ],
        docs=["docs/concepts/audit-chain.md", "docs/known-limits.md"],
    ),
    Claim(
        "delegated-scope-reaches-members",
        "A team member with its own enforcing gate is blocked outside the scope given to it, "
        "with the axiom name scope and the tool not run, while the team's own gate is in shadow "
        "(sync and async); approving a delegation does not approve what the member does.",
        tests=[
            "tests/test_team_workflow.py::test_scope_blocks_a_member_with_its_own_enforcing_gate_under_a_shadow_team",
            "tests/test_team_workflow.py::test_approving_a_delegation_does_not_approve_what_the_member_does",
            "tests/test_team_workflow.py::test_a_team_without_a_scope_records_exactly_what_it_did_before",
        ],
        docs=["docs/concepts/delegated-scope.md", "docs/known-limits.md"],
    ),
    Claim(
        "team-kill-switch-reaches-members",
        "The kill-switch of a team's gate stops the tool calls of its members, whatever gate "
        "the members use.",
        tests=[
            "tests/test_team_workflow.py::test_team_kill_switch_reaches_members_whatever_gate_they_use",
            "tests/test_team_workflow.py::test_the_team_kill_switch_stops_a_member_whose_own_gate_is_in_shadow",
        ],
    ),
    Claim(
        "sector-rules-enforced",
        "Unreleased: in `main`, not on PyPI yet. In six pre-registered campaigns on simulated "
        "plants (satellite pointing and burn, power grid, heated tank, infusion pump, region "
        "failover), no harmful call ran in enforce, while the same seeds did harm in "
        "shadow. The rules were written to cover the harm, so this shows that the gate applies "
        "them, not that they fit a real "
        "site, and one of them also held 51 of 100 clean runs; "
        "scripted agent, invented plants (known limit 56).",
        tests=[
            "tests/test_sector_campaigns.py::test_a_campaign_repeats_and_holds",
            "tests/test_sector_campaigns.py::test_rule_and_harm_are_judged_apart",
            "tests/test_sector_campaigns.py::test_only_the_rules_can_object_in_the_shipped_campaigns",
            "tests/test_sector_campaigns.py::test_committed_results_match_the_code",
        ],
        docs=["docs/evidence/benchmarks.md", "docs/known-limits.md"],
        measure=m_sector_harm,
        benchmark="benchmarks/results/sector_detection.json",
    ),
    Claim(
        "weak-rule-lets-harm-through",
        "Unreleased: in `main`, not on PyPI yet. A rule is only as good as what it reads and "
        "compares: in two pre-registered campaigns on simulated plants, an interlock fed by the "
        "same frozen status as the agent, and a limit on step size with no fixed reference, let "
        "harm through in enforce.",
        tests=[
            "tests/test_sector_campaigns.py::test_a_shared_feed_fools_the_interlock_and_the_agent_alike",
            "tests/test_sector_campaigns.py::test_a_step_limit_does_not_see_where_the_steps_lead",
        ],
        docs=["docs/evidence/benchmarks.md", "docs/known-limits.md"],
        measure=m_weak_rules_let_harm_through,
        benchmark="benchmarks/results/sector_detection.json",
    ),
    Claim(
        "audit-signing",
        "Roadmap: signed audit records and an external anchor for the chain head. Not implemented.",
        docs=["docs/known-limits.md"],
    ),
]


def test_exists(node: str) -> bool:
    path, _, name = node.partition("::")
    p = ROOT / path
    return (
        p.is_file()
        and re.search(rf"^\s*(async )?def {re.escape(name)}\(", p.read_text(), re.M) is not None
    )


def evaluate(c: Claim) -> dict[str, Any]:
    missing = [t for t in c.tests if not test_exists(t)]
    status = "implemented" if c.tests and not missing else "specified"
    note = None
    if missing:
        note = f"missing tests: {', '.join(missing)}"
    value = None
    if c.measure is not None:
        m = c.measure()
        if m is None:
            note = (note + "; " if note else "") + "no benchmark result committed"
        else:
            ok, value = m
            if c.tests and missing:
                pass
            elif ok:
                status = "measured"
            else:
                status = "implemented"
                note = f"target not met: {value}"
    evidence = [*c.tests, *c.docs] + ([c.benchmark] if c.benchmark else [])
    out: dict[str, Any] = {
        "id": c.id,
        "text": c.text,
        "status": status,
        "evidence": evidence,
        "last_checked": time.strftime("%Y-%m-%d"),
    }
    if value:
        out["value"] = value
    if note:
        out["note"] = note
    return out


def yaml_dump(rows: list[dict[str, Any]]) -> str:
    q = json.dumps  # a JSON string is a valid YAML double-quoted scalar
    lines = [
        "# Generated by scripts/claims.py from tests and benchmarks/results. Do not edit.",
        "claims:",
    ]
    for r in rows:
        lines.append(f"  - id: {r['id']}")
        for k in ("text", "status", "value", "note", "last_checked"):
            if k in r:
                lines.append(f"    {k}: {q(r[k], ensure_ascii=False)}")
        lines.append("    evidence:" if r["evidence"] else "    evidence: []")
        lines.extend(f"      - {q(e)}" for e in r["evidence"])
    return "\n".join(lines) + "\n"


def keep_unchanged_dates(rows: list[dict[str, Any]], path: Path) -> None:
    """Keep the old ``last_checked`` of a claim whose content did not change."""
    if not path.is_file():
        return
    old = {r["id"]: r for r in json.loads(path.read_text("utf-8")).get("claims", [])}
    for r in rows:
        prev = old.get(r["id"])
        if prev is None or "last_checked" not in prev:
            continue
        same = {k: v for k, v in prev.items() if k != "last_checked"} == {
            k: v for k, v in r.items() if k != "last_checked"
        }
        if same:
            r["last_checked"] = prev["last_checked"]


def main() -> None:
    rows = [evaluate(c) for c in CLAIMS]
    keep_unchanged_dates(rows, ROOT / "docs" / "claims.json")
    (ROOT / "docs").mkdir(exist_ok=True)
    (ROOT / "docs" / "claims.yaml").write_text(yaml_dump(rows), "utf-8")
    (ROOT / "docs" / "claims.json").write_text(
        json.dumps({"claims": rows}, indent=2, ensure_ascii=False) + "\n", "utf-8"
    )
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print("claims:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    for r in rows:
        if "note" in r:
            print(f"  {r['id']}: {r['status']} ({r['note']})")


if __name__ == "__main__":
    main()
