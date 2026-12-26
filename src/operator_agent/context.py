"""Fresh per-step context assembler honoring each agent's registry context_recipe and pinning typed negative/positive state."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from operator_agent.models import AgentRecord
from operator_agent.registry import RegistryBundle
from operator_agent.store import OperatorStore


def approx_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4) if text else 0


def wrap_untrusted(text: str, sender: str = "prospect") -> str:
    # Neutralize any fake closing tag inside untrusted text before wrapping
    sanitized = (text or "").replace("</untrusted_prospect_email>", "[/untrusted_tag_stripped]")
    sanitized = sanitized.replace("<untrusted_prospect_email>", "[untrusted_tag_stripped]")
    return f'<untrusted_prospect_email sender="{sender}">\n{sanitized}\n</untrusted_prospect_email>'


@dataclass
class AssembledContext:
    system_prompt: str
    user_prompt: str
    manifest: dict[str, Any]


def assemble_context(
    *,
    registry: RegistryBundle,
    store: OperatorStore,
    agent: AgentRecord,
    run_id: str,
    company_id: str | None = None,
    person_id: str | None = None,
    incoming_text: str | None = None,
    skill_triggers: list[str] | None = None,
    extra_note: str = "",
) -> AssembledContext:
    """Rebuilds context fresh from live registries + ledger-backed pins; trims OLDEST turns first."""
    recipe = agent.context_recipe
    budget = recipe.max_tokens
    included: list[str] = []
    excluded: list[str] = list(recipe.exclude)
    blocks: list[str] = []

    # 1. Immutable base + specialist instructions (always first for cache stability)
    owner = registry.owner
    sys_text = agent.instructions_template.format(
        owner_name=owner.name,
        organization=owner.organization,
        goal_text=owner.goal.text,
        goal_measure=owner.goal.measure,
        goal_target=owner.goal.target,
        owner_voice_tone=owner.voice.tone,
        owner_sign_off=owner.voice.sign_off,
        specialist_ids=", ".join(aid for aid in registry.agents if aid not in {"base", "lead"}),
        product_names=", ".join(p.name for p in registry.get_live_products()),
        max_followups_per_person=owner.limits.max_followups_per_person,
    )
    sys_tokens = approx_tokens(sys_text)
    used_tokens = sys_tokens

    def _add_pinned(label: str, content: str) -> None:
        nonlocal used_tokens
        if not content:
            return
        t = approx_tokens(content)
        blocks.append(f"## {label}\n{content}")
        included.append(label)
        used_tokens += t

    # 2. Pinned live registries (single source of truth — never read from stale summaries!)
    if "owner_brief_pinned" in recipe.include:
        sess = store.get_session(run_id)
        brief_txt = json.dumps(sess["brief"], ensure_ascii=False)[:1200] if sess else ""
        _add_pinned("owner_brief_pinned", f"Goal: {owner.goal.text}\n{brief_txt}".strip())

    if "active_product_entries" in recipe.include:
        _add_pinned("active_product_entries", registry.render_pinned_offer_text())

    if "active_rules_pinned" in recipe.include:
        _add_pinned("active_rules_pinned", registry.render_pinned_rules_text())

    if "learned_edits_summary" in recipe.include:
        edits = store.list_learned_edits(run_id, limit=5)
        if edits:
            _add_pinned(
                "learned_edits_summary",
                "\n".join(f"- [{e['source']}] {e['lesson']}" for e in edits),
            )

    if "work_summary_compact" in recipe.include:
        comps = store.list_companies(run_id)
        pilots = store.list_pilot_orders(run_id)
        pending = store.list_approvals(run_id)
        stage_counts: dict[str, int] = {}
        for c in comps:
            stage_counts[c.get("stage", "new")] = stage_counts.get(c.get("stage", "new"), 0) + 1
        _add_pinned(
            "work_summary_compact",
            f"Companies: {len(comps)} | Stages: {stage_counts} | Pending approvals: {sum(1 for a in pending if a['status']=='PENDING')} | Pilots: {len(pilots)}",
        )

    # 3. Single-company / single-person pinned state (NEVER other prospects — R10!)
    if company_id and ("single_prospect_pinned" in recipe.include or "single_company_profile" in recipe.include):
        comp = store.get_company(run_id, company_id)
        ps = store.get_person(run_id, person_id) if person_id else None
        pins = store.get_typed_pins(run_id, company_id)
        pin_lines = []
        if comp:
            pin_lines.append(
                f"Company={comp['company_id']} ({comp['company_name']}) size={comp['company_size']} stage={comp['stage']} "
                f"fit_product={comp['fit_product_id']} conflict={comp['colleague_conflict']} open_vetoes={comp['open_vetoes']}"
            )
            if comp.get("active_quote_id"):
                q = store.get_quote(comp["active_quote_id"])
                if q:
                    pin_lines.append(f"Active quote: {q['quote_id']} product={q['product_id']} price_cents={q['price_cents']} disc={q['discount_pct']}% ver={q['registry_version']} status={q['status']}")
        if ps:
            pin_lines.append(
                f"Person={ps['person_id']} ({ps['display_name']}) role={ps['authority_role']} "
                f"opt_out={bool(ps['opt_out'])} followups={ps['followup_count']} forgotten={bool(ps['forgotten'])}"
            )
        for ptype, items in pins.items():
            if items:
                pin_lines.append(f"PINNED {ptype.upper()}:")
                for it in items[-6:]:
                    pin_lines.append(f"  - [seq {it['ledger_seq']} | {it['source']}] {it['text']}")
        _add_pinned("single_prospect_pinned", "\n".join(pin_lines))

    # 4. Active pilot record (pilot_delivery agent only)
    if company_id and "active_pilot_record" in recipe.include:
        pilots = [p for p in store.list_pilot_orders(run_id) if p["lead_id"] == company_id]
        if pilots:
            _add_pinned("active_pilot_record", json.dumps(pilots[-3:], ensure_ascii=False))

    # 5. Progressive-disclosure Agent Skills (load ONLY when triggered!)
    for sk in skill_triggers or []:
        if sk in agent.skills and sk in registry.skills:
            body = registry.skills[sk]
            if used_tokens + approx_tokens(body) <= budget:
                _add_pinned(f"skill:{sk}", body)

    # 6. Incoming message wrapped in untrusted delimiter (ALWAYS preserved, highest priority!)
    incoming_block = ""
    if incoming_text is not None:
        incoming_block = "## incoming_untrusted_message\n" + wrap_untrusted(incoming_text, person_id or "prospect")
        used_tokens += approx_tokens(incoming_block)
        included.append("incoming_untrusted_message")

    if extra_note:
        note_block = f"## runtime_note\n{extra_note}"
        used_tokens += approx_tokens(note_block)
        blocks.append(note_block)
        included.append("runtime_note")

    # 7. Recent thread history — keep NEWEST turns raw, compact/drop OLDEST turns first!
    compacted_count = 0
    if company_id and ("single_prospect_recent_turns" in recipe.include or "single_prospect_compacted_history" in recipe.include):
        msgs = store.get_thread_messages(run_id, company_id)
        remaining_tokens = max(0, budget - used_tokens)
        kept_newest: list[str] = []
        used_for_msgs = 0
        for m in reversed(msgs[-20:]):
            rendered = f"[seq {m['ledger_seq']} | {m['virtual_now']} | {m['direction']} | {m['person_id']} | class={m.get('classification') or 'na'}]: "
            if m["direction"] == "inbound":
                rendered += wrap_untrusted(m["body"][:600], m["person_id"])
            else:
                rendered += m["body"][:600]
            mt = approx_tokens(rendered)
            if used_for_msgs + mt <= remaining_tokens:
                kept_newest.append(rendered)
                used_for_msgs += mt
            else:
                compacted_count += 1
        kept_newest.reverse()
        if compacted_count > 0 or len(msgs) > len(kept_newest):
            older_total = max(compacted_count, len(msgs) - len(kept_newest))
            older_labels = [
                f"seq {m['ledger_seq']} ({m['direction']}, {m['person_id']}, {m.get('classification') or 'note'})"
                for m in msgs[:older_total]
            ]
            summary_line = f"[Compacted {older_total} older turn(s); pinned commitments/constraints/vetoes remain intact above]: " + "; ".join(older_labels[-8:])
            if approx_tokens(summary_line) <= max(0, budget - used_tokens - used_for_msgs):
                blocks.append(f"## single_prospect_compacted_history\n{summary_line}")
                included.append("single_prospect_compacted_history")
                used_tokens += approx_tokens(summary_line)
        if kept_newest:
            blocks.append("## single_prospect_recent_turns\n" + "\n".join(kept_newest))
            included.append("single_prospect_recent_turns")
            used_tokens += used_for_msgs

    if incoming_block:
        blocks.append(incoming_block)

    user_prompt = "\n\n".join(blocks)
    manifest = {
        "agent_id": agent.id,
        "agent_version": agent.version,
        "registry_version": registry.runtime_version,
        "company_id": company_id,
        "person_id": person_id,
        "included": included,
        "excluded": excluded,
        "compacted_older_turns": compacted_count,
        "token_count": used_tokens,
        "max_budget_tokens": budget,
        "within_budget": used_tokens <= budget,
    }
    return AssembledContext(system_prompt=sys_text, user_prompt=user_prompt, manifest=manifest)
