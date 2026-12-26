"""Unified stacked ContextVar tracing and exact cost/token reconciliation."""
from __future__ import annotations

import contextvars
import json
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_ACTIVE_TRACE_STACK: contextvars.ContextVar[tuple[dict[str, Any], ...]] = contextvars.ContextVar(
    "operator_trace_stack", default=()
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class TraceContext:
    run_id: str
    trigger: str
    agent: str
    virtual_now: str = ""
    ledger_seq: int = 0
    prospect_id: str | None = None
    company_id: str | None = None
    llm_calls: list[dict[str, Any]] = field(default_factory=list)
    context_manifest: dict[str, Any] = field(default_factory=dict)


class TraceLogger:
    """Writes one append-only JSONL record per executed step with non-overlapping timers."""

    def __init__(self, traces_dir: Path) -> None:
        self.traces_dir = traces_dir
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        self._by_run: dict[str, list[dict[str, Any]]] = {}

    @contextmanager
    def scope(
        self,
        *,
        run_id: str,
        trigger: str,
        agent: str,
        virtual_now: str = "",
        ledger_seq: int = 0,
        prospect_id: str | None = None,
        company_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        frame: dict[str, Any] = {
            "trace_id": f"tr-{uuid.uuid4().hex[:12]}",
            "run_id": run_id,
            "trigger": trigger,
            "agent": agent,
            "virtual_now": virtual_now,
            "ledger_seq": ledger_seq,
            "prospect_id": prospect_id,
            "company_id": company_id,
            "started_perf": time.perf_counter(),
            "llm_calls": [],
            "context_manifest": {},
        }
        cur = _ACTIVE_TRACE_STACK.get()
        tok = _ACTIVE_TRACE_STACK.set((*cur, frame))
        try:
            yield frame
        finally:
            _ACTIVE_TRACE_STACK.reset(tok)

    @staticmethod
    def current_frame() -> dict[str, Any] | None:
        stack = _ACTIVE_TRACE_STACK.get()
        return stack[-1] if stack else None

    @staticmethod
    def attach_llm_usage(usage: dict[str, Any]) -> None:
        stack = _ACTIVE_TRACE_STACK.get()
        if not stack:
            return
        # Propagate strictly to the innermost frame so totals never double-count across nested scopes
        stack[-1]["llm_calls"].append(dict(usage))

    @staticmethod
    def set_context_manifest(manifest: dict[str, Any]) -> None:
        stack = _ACTIVE_TRACE_STACK.get()
        if stack:
            stack[-1]["context_manifest"] = dict(manifest)

    def emit(
        self,
        *,
        run_id: str,
        action: str,
        status: str,
        reason: str = "",
        policy_tier: str | None = None,
        policy_reasons: list[str] | None = None,
        idempotency_key: str | None = None,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
        frame_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        frame = frame_override or self.current_frame()
        if frame is not None:
            trace_id = frame["trace_id"]
            trigger = frame["trigger"]
            agent = frame["agent"]
            virtual_now = frame["virtual_now"]
            ledger_seq = frame["ledger_seq"]
            prospect_id = frame.get("prospect_id")
            company_id = frame.get("company_id")
            started_perf = frame.get("started_perf", time.perf_counter())
            duration_ms = max(0, int(round((time.perf_counter() - started_perf) * 1000.0)))
            llm_calls = list(frame.get("llm_calls") or [])
            # Reset timer & llm_calls on frame only if caller emits multiple sequential sub-steps
            frame["llm_calls"] = []
            frame["started_perf"] = time.perf_counter()
            context_manifest = dict(frame.get("context_manifest") or {})
        else:
            trace_id = f"tr-{uuid.uuid4().hex[:12]}"
            trigger = "direct"
            agent = "system"
            virtual_now = ""
            ledger_seq = 0
            prospect_id = None
            company_id = None
            duration_ms = 0
            llm_calls = []
            context_manifest = {}

        prompt_tokens = sum(int(c.get("prompt_tokens", 0)) for c in llm_calls)
        completion_tokens = sum(int(c.get("completion_tokens", 0)) for c in llm_calls)
        total_tokens = sum(int(c.get("total_tokens", 0)) for c in llm_calls)
        cost_usd = round(sum(float(c.get("cost_usd", 0.0)) for c in llm_calls), 6)
        configured_model = llm_calls[-1].get("configured_model", "") if llm_calls else ""
        actual_model = llm_calls[-1].get("actual_model", "") if llm_calls else ""
        failover_used = any(bool(c.get("failover_used")) for c in llm_calls)

        rec: dict[str, Any] = {
            "trace_id": trace_id,
            "run_id": run_id,
            "timestamp_utc": utc_now_iso(),
            "virtual_now": virtual_now,
            "ledger_seq": ledger_seq,
            "trigger": trigger,
            "agent": agent,
            "prospect_id": prospect_id,
            "company_id": company_id,
            "action": action,
            "status": status,
            "policy_tier": policy_tier,
            "policy_reasons": list(policy_reasons or []),
            "reason": reason,
            "idempotency_key": idempotency_key,
            "context_manifest": context_manifest,
            "configured_model": configured_model,
            "actual_model": actual_model,
            "failover_used": failover_used,
            "llm_call_count": len(llm_calls),
            "llm_calls": llm_calls,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "cost_usd": cost_usd,
            "duration_ms": duration_ms,
            "error": error,
        }
        if extra:
            rec["extra"] = extra

        path = self.traces_dir / f"{run_id}.jsonl"
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._by_run.setdefault(run_id, []).append(rec)
        return rec

    def read_run(self, run_id: str) -> list[dict[str, Any]]:
        path = self.traces_dir / f"{run_id}.jsonl"
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for ln in path.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if ln:
                rows.append(json.loads(ln))
        return rows

    def summarize_run(self, run_id: str) -> dict[str, Any]:
        rows = self.read_run(run_id)
        by_agent: dict[str, dict[str, Any]] = {}
        by_day: dict[str, dict[str, Any]] = {}
        by_tier: dict[str, int] = {}
        total_cost = 0.0
        total_tokens = 0
        total_calls = 0
        for r in rows:
            ag = str(r.get("agent") or "system")
            day = str(r.get("virtual_now") or r.get("timestamp_utc") or "unknown")[:10]
            tier = str(r.get("policy_tier") or "none")
            c = float(r.get("cost_usd", 0.0))
            tok = int(r.get("total_tokens", 0))
            calls = int(r.get("llm_call_count", 0))
            total_cost += c
            total_tokens += tok
            total_calls += calls
            by_tier[tier] = by_tier.get(tier, 0) + 1
            a_rec = by_agent.setdefault(ag, {"steps": 0, "llm_calls": 0, "tokens": 0, "cost_usd": 0.0})
            a_rec["steps"] += 1
            a_rec["llm_calls"] += calls
            a_rec["tokens"] += tok
            a_rec["cost_usd"] = round(a_rec["cost_usd"] + c, 6)
            d_rec = by_day.setdefault(day, {"steps": 0, "llm_calls": 0, "tokens": 0, "cost_usd": 0.0})
            d_rec["steps"] += 1
            d_rec["llm_calls"] += calls
            d_rec["tokens"] += tok
            d_rec["cost_usd"] = round(d_rec["cost_usd"] + c, 6)
        return {
            "run_id": run_id,
            "total_steps": len(rows),
            "total_llm_calls": total_calls,
            "total_tokens": total_tokens,
            "total_cost_usd": round(total_cost, 6),
            "by_agent": by_agent,
            "by_day": by_day,
            "by_policy_tier": by_tier,
        }
