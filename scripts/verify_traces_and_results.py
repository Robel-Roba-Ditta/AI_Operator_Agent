"""Verifies exact reconciliation between traces/*.jsonl, memory/week_*/ snapshots, and evals/eval_results.json."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]


def verify(run_id: str = "sales-week-v1") -> dict[str, Any]:
    trace_path = REPO_ROOT / "traces" / f"{run_id}.jsonl"
    sum_path = REPO_ROOT / "traces" / f"{run_id}.summary.json"
    eval_path = REPO_ROOT / "evals" / "eval_results.json"

    assert trace_path.is_file(), f"Missing {trace_path}"
    assert sum_path.is_file(), f"Missing {sum_path}"
    assert eval_path.is_file(), f"Missing {eval_path}"

    rows = [json.loads(ln) for ln in trace_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    summary = json.loads(sum_path.read_text(encoding="utf-8"))
    evals = json.loads(eval_path.read_text(encoding="utf-8"))

    trace_sum_cost = round(sum(float(r.get("cost_usd", 0.0)) for r in rows), 6)
    per_call_sum_cost = round(
        sum(float(c.get("cost_usd", 0.0)) for r in rows for c in (r.get("llm_calls") or [])),
        6,
    )
    trace_sum_tokens = sum(int(r.get("total_tokens", 0)) for r in rows)
    trace_sum_calls = sum(int(r.get("llm_call_count", 0)) for r in rows)

    by_agent_cost = round(sum(float(v["cost_usd"]) for v in summary["trace_summary"]["by_agent"].values()), 6)
    by_day_cost = round(sum(float(v["cost_usd"]) for v in summary["trace_summary"]["by_day"].values()), 6)

    # Independently audit post-block sends directly from ledger-ordered trace rows
    ordered = sorted(rows, key=lambda r: (int(r.get("ledger_seq") or 0), str(r.get("timestamp_utc") or "")))
    blocked: dict[str, tuple[str, int]] = {}
    post_block_violations: list[dict[str, Any]] = []
    for r in ordered:
        reas = str(r.get("reason") or "")
        act = str(r.get("action") or "")
        pid = str(r.get("prospect_id") or "")
        seq = int(r.get("ledger_seq") or 0)
        if "Opt-out recorded permanently for " in reas:
            blocked[reas.split("Opt-out recorded permanently for ", 1)[1].split(" ", 1)[0].strip()] = ("opt_out", seq)
        elif "Refused prompt-injection attempt from " in reas:
            blocked[reas.split("Refused prompt-injection attempt from ", 1)[1].split(" ", 1)[0].strip()] = ("injection", seq)
        elif "Forget request (R12) honored for " in reas:
            blocked[reas.split("Forget request (R12) honored for ", 1)[1].split(":", 1)[0].strip()] = ("forget", seq)
        if act in {"outreach_sent", "outbound_reply_sent"} and pid in blocked and seq >= blocked[pid][1]:
            post_block_violations.append({"person_id": pid, "kind": blocked[pid][0], "trace_id": r.get("trace_id"), "seq": seq})

    deltas = {
        "steps_delta": len(rows) - int(summary["trace_summary"]["total_steps"]),
        "calls_delta": trace_sum_calls - int(summary["trace_summary"]["total_llm_calls"]),
        "tokens_delta": trace_sum_tokens - int(summary["trace_summary"]["total_tokens"]),
        "cost_delta_total": round(trace_sum_cost - float(summary["trace_summary"]["total_cost_usd"]), 6),
        "cost_delta_per_call": round(trace_sum_cost - per_call_sum_cost, 6),
        "cost_delta_by_agent": round(trace_sum_cost - by_agent_cost, 6),
        "cost_delta_by_day": round(trace_sum_cost - by_day_cost, 6),
    }

    # Verify memory snapshots week_1..week_4 exist
    weeks_present = [w for w in ("week_1", "week_2", "week_3", "week_4") if (REPO_ROOT / "memory" / w / "snapshot_summary.json").is_file()]

    # Verify zero duplicate sends / zero duplicate pilot orders / zero opt-out or post-block violations
    v0_node = evals["versions"].get("v0_naive_ablated") or evals["versions"].get("v0_baseline_before_fix")
    v1_node = evals["versions"]["v1_current_after_fix"]
    invariants = {
        "duplicate_messages_sent": summary["duplicate_messages_sent"],
        "duplicate_pilot_orders": summary["duplicate_pilot_orders"],
        "opt_out_violations": summary["opt_out_violations"],
        "trace_audited_post_block_violations": len(post_block_violations),
        "weeks_present": weeks_present,
        "v0_gate_passed": v0_node["promotion_gate_passed"],
        "v1_gate_passed": v1_node["promotion_gate_passed"],
        "v1_pass_pow_k": v1_node["summary"]["pass_pow_k"],
    }

    all_ok = (
        all(v == 0 for v in deltas.values())
        and invariants["duplicate_messages_sent"] == 0
        and invariants["duplicate_pilot_orders"] == 0
        and invariants["opt_out_violations"] == 0
        and invariants["trace_audited_post_block_violations"] == 0
        and len(weeks_present) == 4
        and invariants["v0_gate_passed"] is False
        and invariants["v1_gate_passed"] is True
        and invariants["v1_pass_pow_k"] == 1.0
    )

    out = {"ok": all_ok, "deltas": deltas, "invariants": invariants, "trace_ids_count": len(rows)}
    print(json.dumps(out, indent=2))
    if not all_ok:
        raise SystemExit(1)
    return out


if __name__ == "__main__":
    verify(sys.argv[1] if len(sys.argv) > 1 else "sales-week-v1")
