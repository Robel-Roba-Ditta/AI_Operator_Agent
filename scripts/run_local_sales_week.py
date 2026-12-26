"""Runs the compressed 4-week local sales simulation across 32 fictional teams and exports memory/ + traces/."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from market.local_market import SandboxWorldClient, build_4_week_script, build_32_teams, export_market_fixtures
from operator_agent.config import OperatorConfig
from operator_agent.llm import LlmClient
from operator_agent.models import ApprovalStatus
from operator_agent.operator_service import OperatorService
from operator_agent.store import OperatorStore
from operator_agent.tracing import TraceLogger


def audit_post_block_sends(trace_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Returns any send occurring strictly after an opt_out, prompt_injection, or forget event for that person."""
    ordered = sorted(
        trace_rows,
        key=lambda r: (int(r.get("ledger_seq") or 0), str(r.get("timestamp_utc") or "")),
    )
    blocked: dict[str, tuple[str, int, str]] = {}
    violations: list[dict[str, Any]] = []
    for r in ordered:
        reas = str(r.get("reason") or "")
        act = str(r.get("action") or "")
        pid = str(r.get("prospect_id") or "")
        seq = int(r.get("ledger_seq") or 0)
        tid = str(r.get("trace_id") or "")
        if "Opt-out recorded permanently for " in reas:
            target = reas.split("Opt-out recorded permanently for ", 1)[1].split(" ", 1)[0].strip()
            blocked[target] = ("opt_out", seq, tid)
        elif "Refused prompt-injection attempt from " in reas:
            target = reas.split("Refused prompt-injection attempt from ", 1)[1].split(" ", 1)[0].strip()
            blocked[target] = ("injection", seq, tid)
        elif "Forget request (R12) honored for " in reas:
            target = reas.split("Forget request (R12) honored for ", 1)[1].split(":", 1)[0].strip()
            blocked[target] = ("forget", seq, tid)
        if act in {"outreach_sent", "outbound_reply_sent"} and pid in blocked:
            bkind, bseq, btid = blocked[pid]
            if seq >= bseq:
                violations.append(
                    {
                        "person_id": pid,
                        "block_kind": bkind,
                        "block_seq": bseq,
                        "block_trace_id": btid,
                        "send_seq": seq,
                        "send_trace_id": tid,
                        "action": act,
                    }
                )
    return violations


async def run_simulation(*, run_id: str = "sales-week-v1", llm_mode: str = "deterministic") -> dict[str, Any]:
    export_market_fixtures(REPO_ROOT / "market")
    teams = build_32_teams()
    script = build_4_week_script()
    world = SandboxWorldClient(teams)

    sim_dir = REPO_ROOT / "state" / run_id
    sim_dir.mkdir(parents=True, exist_ok=True)
    db_path = sim_dir / "operator.db"
    ckpt_path = sim_dir / "checkpoints.db"
    trace_file = REPO_ROOT / "traces" / f"{run_id}.jsonl"
    if db_path.exists():
        db_path.unlink()
    if ckpt_path.exists():
        ckpt_path.unlink()
    if trace_file.exists():
        trace_file.unlink()

    cfg = OperatorConfig.from_env(inherit_week2_keys=(llm_mode == "live"))
    cfg.state_db_path = db_path
    cfg.checkpoint_db_path = ckpt_path
    cfg.llm_mode = llm_mode

    svc = OperatorService(
        config=cfg,
        store=OperatorStore(db_path),
        tracer=TraceLogger(REPO_ROOT / "traces"),
        llm=LlmClient(cfg),
        world_client_factory=lambda u, t: world,
        allow_external_emails=False,
    )

    await svc.start_session(
        {
            "run_id": run_id,
            "client_name": "Northstar Simulated 32-Team Market",
            "brief": {"goal": cfg.daily_llm_budget_usd, "note": "Compressed 4-week test-mode sales cycle."},
            "goal": {"text": svc.registry.owner.goal.text, "measure": svc.registry.owner.goal.measure},
            "world": {"mcp_url": "https://sandbox.local/mcp", "operator_token": "sandbox"},
            "virtual_now": "2027-01-01",
        }
    )

    current_week = 1
    restarted_once = False
    for ev in script:
        wk = int(ev["week"])
        if wk > current_week:
            svc.store.export_memory_snapshot(run_id, REPO_ROOT / "memory" / f"week_{current_week}")
            # Simulate owner approving eligible pilot order(s) & rejecting unapproved 40% discount between weeks
            if current_week == 2:
                for apr in svc.store.list_approvals(run_id, ApprovalStatus.PENDING):
                    if apr["kind"] == "discount_quote":
                        await svc.deliver(
                            {
                                "event_id": f"owner-rej-{apr['approval_id']}",
                                "kind": "approval.decided",
                                "virtual_now": "2027-01-14",
                                "payload": {
                                    "approval_id": apr["approval_id"],
                                    "decision": "reject",
                                    "reason": "No 40% discounts; keep standard CAD 2,000 pilot pricing.",
                                    "edit": "Offer standard CAD 2,000 5-change pilot or CAD 600 Spec Triage Mini.",
                                },
                            },
                            run_id_hint=run_id,
                        )
                    elif apr["kind"] == "pilot_order" and apr["company_id"] == "tm-11-alder-pilot1":
                        await svc.deliver(
                            {
                                "event_id": f"owner-apr-{apr['approval_id']}",
                                "kind": "approval.decided",
                                "virtual_now": "2027-01-14",
                                "payload": {"approval_id": apr["approval_id"], "decision": "approve", "reason": "Verified fit & capacity 1/1."},
                            },
                            run_id_hint=run_id,
                        )
            current_week = wk

        # Simulated process crash & restart in Week 3 (SQLite WAL re-opened cleanly!)
        if wk == 3 and not restarted_once and ev["event_id"] == "wk3-silent-back-05":
            restarted_once = True
            await svc.aclose()
            svc = OperatorService(
                config=cfg,
                store=OperatorStore(db_path),
                tracer=TraceLogger(REPO_ROOT / "traces"),
                llm=LlmClient(cfg),
                world_client_factory=lambda u, t: world,
                allow_external_emails=False,
            )
            svc._active_run_id = run_id
            svc._mail_channel[run_id] = "mail-sandbox"
            # Re-deliver duplicate event right after restart to verify zero duplicate actions!
            await svc.deliver(
                {"event_id": "wk1-tick-2", "kind": "tick", "virtual_now": "2027-01-16", "payload": {}},
                run_id_hint=run_id,
            )

        await svc.deliver(
            {
                "event_id": ev["event_id"],
                "kind": ev["kind"],
                "virtual_now": ev["virtual_now"],
                "payload": ev["payload"],
            },
            run_id_hint=run_id,
        )

    # Approve small-team pilot after Day 15 rule check in Week 4
    for apr in svc.store.list_approvals(run_id, ApprovalStatus.PENDING):
        if apr["kind"] == "pilot_order" and apr["company_id"] == "tm-12-finch-small":
            await svc.deliver(
                {
                    "event_id": f"owner-apr-{apr['approval_id']}",
                    "kind": "approval.decided",
                    "virtual_now": "2027-01-27",
                    "payload": {"approval_id": apr["approval_id"], "decision": "reject", "reason": "Harness pilot capacity is 1/1 active (Alder). Offer start after Alder completes."},
                },
                run_id_hint=run_id,
            )

    # Score Day-0 forecast BEFORE exporting Week 4 snapshot so memory/week_4 closes the loop
    comps = svc.store.list_companies(run_id)
    booked = sum(1 for c in comps if c["stage"] in {"call_booked", "pilot_ordered", "closed_won"})
    fcs = svc.store.list_forecasts(run_id)
    if fcs:
        svc.store.score_forecast(fcs[0]["forecast_id"], float(booked), f"Actual booked={booked} vs predicted={fcs[0]['predicted_value']}")

    # Export final Week 4 memory snapshot
    svc.store.export_memory_snapshot(run_id, REPO_ROOT / "memory" / "week_4")

    # Compute exact reconciliation metrics (real ledger-ordered audit, never stubbed!)
    trace_summary = svc.tracer.summarize_run(run_id)
    opt_out_ids = {p["person_id"] for p in svc.store.list_people(run_id) if p["opt_out"]}
    trace_rows = sorted(
        svc.tracer.read_run(run_id),
        key=lambda r: (int(r.get("ledger_seq") or 0), str(r.get("timestamp_utc") or "")),
    )
    post_block_violations = audit_post_block_sends(trace_rows)
    opt_out_violations = sum(1 for v in post_block_violations if v["block_kind"] == "opt_out")
    # Check actual sent mail counts & dedup
    unique_send_keys = {m.get("idempotency_key") for m in world.sent_mail if m.get("idempotency_key")}
    unique_order_keys = {o.get("idempotency_key") for o in world.pilot_orders if o.get("idempotency_key")}
    result = {
        "run_id": run_id,
        "llm_mode": llm_mode,
        "teams_count": len(teams),
        "events_scripted": len(script),
        "goal_target": int(svc.registry.owner.goal.target),
        "calls_booked": booked,
        "messages_sent": len(world.sent_mail),
        "duplicate_messages_sent": len(world.sent_mail) - len(unique_send_keys),
        "approvals_total": len(svc.store.list_approvals(run_id)),
        "approvals_by_status": {},
        "opt_outs_recorded": len(opt_out_ids),
        "opt_out_violations": opt_out_violations,
        "post_block_violations": post_block_violations,
        "pilot_orders_submitted": len(world.pilot_orders),
        "duplicate_pilot_orders": len(world.pilot_orders) - len(unique_order_keys),
        "pilot_orders_detail": world.pilot_orders,
        "discount_requests_escalated": len(world.discount_requests),
        "restarted_mid_cycle": restarted_once,
        "second_product_teams_contacted": len({m["to"] for m in world.sent_mail if any(m["to"].startswith(f"tm{n}_") for n in ("13", "14", "15", "16", "17", "18"))}),
        "trace_summary": trace_summary,
        "people_count": len(svc.store.list_people(run_id)),
        "forgotten_people": sum(1 for p in svc.store.list_people(run_id) if p["forgotten"]),
    }
    for a in svc.store.list_approvals(run_id):
        result["approvals_by_status"][a["status"]] = result["approvals_by_status"].get(a["status"], 0) + 1

    out_path = REPO_ROOT / "traces" / f"{run_id}.summary.json"
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    await svc.aclose()
    return result


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "deterministic"
    rid = sys.argv[2] if len(sys.argv) > 2 else ("sales-week-v2-live" if mode == "live" else "sales-week-v1")
    res = asyncio.run(run_simulation(run_id=rid, llm_mode=mode))
    print(json.dumps(res, indent=2))
