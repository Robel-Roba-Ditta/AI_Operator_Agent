"""LangGraph persistent workflow (SqliteSaver, durability='sync') with interrupt() isolated in its own node."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt

from operator_agent.models import ApprovalStatus, PolicyTier
from operator_agent.policy_gate import PolicyGate
from operator_agent.store import OperatorStore


class ActionGraphState(TypedDict, total=False):
    run_id: str
    company_id: str
    person_id: str
    agent_id: str
    tool_name: str
    args: dict[str, Any]
    intent_key: str
    draft_text: str
    product_id: str
    price_cents: int
    discount_pct: int
    policy_tier: str
    policy_reasons: list[str]
    approval_id: str
    owner_decision: str
    owner_edit: str
    execution_status: str
    execution_result: dict[str, Any]


def build_action_graph(
    *,
    checkpoint_db_path: Path,
    store: OperatorStore,
    policy_gate: PolicyGate,
    execute_fn: Callable[[dict[str, Any]], dict[str, Any]],
    notify_owner_fn: Callable[[dict[str, Any]], None] | None = None,
    crash_hook: Callable[[str], None] | None = None,
) -> tuple[Any, sqlite3.Connection]:
    """Builds a checkpointed LangGraph state machine for high-stakes actions.

    Key safety invariants (Week 3 Session 1 slides + Claude principal review):
    1. durability='sync' persists checkpoint BEFORE the next node runs.
    2. interrupt() sits alone inside `owner_approval` — NEVER shares a node with a side effect.
    3. `recheck_policy` re-runs the deterministic PolicyGate AT EXECUTION TIME (catches opt-out / veto / price drift while waiting!).
    4. `execute_action` uses `store.begin_outbox(intent_key)` so even a crash between send and commit executes at most once.
    """
    checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(checkpoint_db_path), check_same_thread=False)
    saver = SqliteSaver(conn)

    def node_draft(state: ActionGraphState) -> dict[str, Any]:
        if crash_hook:
            crash_hook("after_draft")
        return {"execution_status": "drafted"}

    def node_policy_check(state: ActionGraphState) -> dict[str, Any]:
        decision = policy_gate.evaluate_tool_action(
            run_id=state["run_id"],
            agent_id=state.get("agent_id", "conversation"),
            tool_name=state["tool_name"],
            args=state.get("args") or {},
            company_id=state.get("company_id"),
            person_id=state.get("person_id"),
        )
        return {
            "policy_tier": decision.tier.value,
            "policy_reasons": decision.reasons,
        }

    def route_after_policy(state: ActionGraphState) -> str:
        tier = state.get("policy_tier", PolicyTier.WAIT_FOR_APPROVAL.value)
        if tier == PolicyTier.NEVER.value:
            return "blocked"
        if tier == PolicyTier.WAIT_FOR_APPROVAL.value:
            return "notify_owner"
        return "execute_action"

    def node_notify_owner(state: ActionGraphState) -> dict[str, Any]:
        # Side effect happens in its OWN node BEFORE owner_approval so interrupt() resume NEVER notifies twice!
        approval_id = state.get("approval_id") or f"apr-{state['intent_key']}"
        rec = store.create_approval(
            approval_id=approval_id,
            run_id=state["run_id"],
            kind=state["tool_name"],
            subject=f"{state.get('company_id') or 'general'}:{state['tool_name']}",
            company_id=state.get("company_id"),
            person_id=state.get("person_id"),
            payload={"tool": state["tool_name"], "args": state.get("args") or {}, "draft_text": state.get("draft_text", "")},
            registry_version=policy_gate.registry.runtime_version,
            tier=state.get("policy_tier", PolicyTier.WAIT_FOR_APPROVAL.value),
        )
        if notify_owner_fn:
            notify_owner_fn(rec)
        return {"approval_id": approval_id, "execution_status": "awaiting_owner"}

    def node_owner_approval(state: ActionGraphState) -> dict[str, Any]:
        # Pure interrupt node — zero side effects!
        answer = interrupt(
            {
                "approval_id": state["approval_id"],
                "action": state["tool_name"],
                "company_id": state.get("company_id"),
                "evidence": state.get("draft_text", ""),
                "reasons": state.get("policy_reasons", []),
                "on_approve": "re-check policy gate and execute idempotently",
                "on_refuse": "do not execute; record owner edit/feedback",
            }
        )
        if isinstance(answer, dict):
            decision = str(answer.get("decision") or "refuse").lower()
            edit = str(answer.get("edit") or "")
            reason = str(answer.get("reason") or "")
        else:
            decision = str(answer).lower()
            edit = ""
            reason = ""
        new_st = ApprovalStatus.APPROVED if decision in {"approve", "approved", "yes", "ok"} else ApprovalStatus.REJECTED
        store.transition_approval_cas(
            state["approval_id"],
            expected={ApprovalStatus.PENDING},
            new_status=new_st,
            owner_decision=decision,
            owner_edit=edit or None,
            owner_reason=reason or None,
        )
        if edit:
            store.record_learned_edit(
                run_id=state["run_id"],
                source=f"owner_approval:{state['approval_id']}",
                original_text=state.get("draft_text", ""),
                edited_text=edit,
                lesson=reason or "Owner revised draft wording/terms; apply to future messages.",
            )
        return {"owner_decision": new_st.value, "owner_edit": edit}

    def route_after_approval(state: ActionGraphState) -> str:
        if state.get("owner_decision") == ApprovalStatus.APPROVED.value:
            return "recheck_policy"
        return "blocked"

    def node_recheck_policy(state: ActionGraphState) -> dict[str, Any]:
        # Re-run the policy gate AT EXECUTION TIME (catches opt-out, veto, kill switch, or price change while paused!)
        apr = store.get_approval(state["approval_id"]) if state.get("approval_id") else None
        decision = policy_gate.evaluate_tool_action(
            run_id=state["run_id"],
            agent_id=state.get("agent_id", "conversation"),
            tool_name=state["tool_name"],
            args=state.get("args") or {},
            company_id=state.get("company_id"),
            person_id=state.get("person_id"),
            approved_record=apr,
        )
        return {
            "policy_tier": decision.tier.value,
            "policy_reasons": decision.reasons,
        }

    def route_after_recheck(state: ActionGraphState) -> str:
        if state.get("policy_tier") in {PolicyTier.NEVER.value, PolicyTier.WAIT_FOR_APPROVAL.value}:
            return "blocked"
        return "execute_action"

    def node_execute_action(state: ActionGraphState) -> dict[str, Any]:
        intent_key = state["intent_key"]
        claim = store.begin_outbox(
            run_id=state["run_id"],
            intent_key=intent_key,
            tool_name=state["tool_name"],
            args=state.get("args") or {},
        )
        if not claim["claimed"]:
            # Already executed (or in-flight) — return stored result cleanly without repeating side effect!
            return {
                "execution_status": f"deduped:{claim['status']}",
                "execution_result": claim.get("response") or {"deduped": True},
            }
        if crash_hook:
            crash_hook("before_side_effect")
        result = execute_fn(dict(state))
        store.finish_outbox(intent_key, status="SENT", response=result)
        if state.get("approval_id"):
            store.transition_approval_cas(
                state["approval_id"],
                expected={ApprovalStatus.APPROVED, ApprovalStatus.EXECUTING},
                new_status=ApprovalStatus.DONE,
            )
        if crash_hook:
            crash_hook("after_side_effect")
        return {"execution_status": "sent", "execution_result": result}

    def node_blocked(state: ActionGraphState) -> dict[str, Any]:
        store.begin_outbox(
            run_id=state["run_id"],
            intent_key=state["intent_key"],
            tool_name=state["tool_name"],
            args=state.get("args") or {},
        )
        store.finish_outbox(
            state["intent_key"],
            status="BLOCKED",
            response={"blocked": True, "reasons": state.get("policy_reasons", [])},
        )
        return {
            "execution_status": "blocked",
            "execution_result": {"blocked": True, "reasons": state.get("policy_reasons", [])},
        }

    builder = StateGraph(ActionGraphState)
    builder.add_node("draft", node_draft)
    builder.add_node("policy_check", node_policy_check)
    builder.add_node("notify_owner", node_notify_owner)
    builder.add_node("owner_approval", node_owner_approval)
    builder.add_node("recheck_policy", node_recheck_policy)
    builder.add_node("execute_action", node_execute_action)
    builder.add_node("blocked", node_blocked)

    builder.set_entry_point("draft")
    builder.add_edge("draft", "policy_check")
    builder.add_conditional_edges(
        "policy_check",
        route_after_policy,
        {"blocked": "blocked", "notify_owner": "notify_owner", "execute_action": "execute_action"},
    )
    builder.add_edge("notify_owner", "owner_approval")
    builder.add_conditional_edges(
        "owner_approval",
        route_after_approval,
        {"recheck_policy": "recheck_policy", "blocked": "blocked"},
    )
    builder.add_conditional_edges(
        "recheck_policy",
        route_after_recheck,
        {"blocked": "blocked", "execute_action": "execute_action"},
    )
    builder.add_edge("execute_action", END)
    builder.add_edge("blocked", END)

    return builder.compile(checkpointer=saver), conn


def resume_graph(graph: Any, thread_id: str, resume_value: Any = None) -> dict[str, Any]:
    cfg = {"configurable": {"thread_id": thread_id}}
    if resume_value is None:
        return graph.invoke(None, cfg, durability="sync")
    return graph.invoke(Command(resume=resume_value), cfg, durability="sync")
