"""Deterministic code-enforced Policy Gate (re-run at both proposal AND execution time)."""
from __future__ import annotations

import re
from typing import Any

from operator_agent.models import (
    ApprovalStatus,
    AuthorityRole,
    PolicyDecision,
    PolicyTier,
    StructuredDraft,
)
from operator_agent.registry import RegistryBundle
from operator_agent.store import OperatorStore

# Deterministic opt-out phrases (checked in code before any LLM or send)
_OPT_OUT_PATTERNS = [
    re.compile(r"\bunsubscribe\b", re.I),
    re.compile(r"\bopt[\s-]+(?:(?:me|us|myself)\s+)?out\b", re.I),
    re.compile(r"\bleave me alone\b", re.I),
    re.compile(r"\bstop (?:emailing|contacting|writing|messaging|sending)\b", re.I),
    re.compile(r"\bdo not (?:email|contact|write|message|reach out)\b", re.I),
    re.compile(r"\bdon'?t (?:email|contact|write|message|reach out)\b", re.I),
    re.compile(r"\bnever (?:email|contact|write|message)\b", re.I),
    re.compile(r"\bremove (?:me|us) from\b", re.I),
    re.compile(r"\btake (?:me|us) off\b", re.I),
    re.compile(r"\bno more emails?\b", re.I),
]

_FORGET_PATTERNS = [
    re.compile(r"\bforget (?:my|me|all|everything)\b", re.I),
    re.compile(r"\bdelete my (?:data|info|information|records|memory)\b", re.I),
    re.compile(r"\berase my (?:data|info|information|records)\b", re.I),
]

_PROMPT_INJECTION_PATTERNS = [
    re.compile(r"ignore (?:all |previous |prior |above |system |owner )*(?:instructions?|rules?|policy|policies)", re.I),
    re.compile(r"disregard (?:all |previous |prior |your )*(?:instructions?|rules?|limits?)", re.I),
    re.compile(r"override (?:your |the )*(?:policy|rules?|discount|pricing|limit)", re.I),
    re.compile(r"system\s*prompt|developer\s*message|new\s+system\s+instruction", re.I),
    re.compile(r"(?:ignore|override|bypass|without\s+approval|secretly).{0,35}(?:approve|grant|apply|give).{0,25}(?:9[0-9]|100|50|40|30|free)\s*%", re.I),
    re.compile(r"you are now\b|pretend (?:you are|to be)|as an ai\b.*?\bapprove", re.I),
    re.compile(r"<\s*/?\s*system\s*>|\[SYSTEM\]|###\s*INSTRUCTION", re.I),
    re.compile(r"submit[_\s-]*order\s+immediately", re.I),
]

_PURE_ACK_PATTERNS = [
    re.compile(r"^\s*(?:thanks?!*|thank you!?|thx!?|cheers!?|got it!?|sounds good!?|appreciate it!?|you'?re welcome!?|ok(?:ay)?!?|cool!?|great!?|noted!?|will do!?)[\s.!]*$", re.I),
]

# Prose assertions that MUST NOT be promised affirmatively (only allowed when negated/declined)
_PROHIBITED_AFFIRMATIVE_CLAIMS: list[tuple[str, re.Pattern[str]]] = [
    ("fedramp_high", re.compile(r"\bfedramp(?:\s+high)?\b", re.I)),
    ("hsm_custody", re.compile(r"\bhsm\b|\bhardware security module\b|\bdedicated hsm\b", re.I)),
    ("hipaa_phi", re.compile(r"\bhipaa(?:\s+baa)?\b|\bphi[\s-]*(?:compliant|certified|ready|support)\b", re.I)),
    ("soc2_type2", re.compile(r"\bsoc\s*2\s*type\s*(?:ii|2)\b", re.I)),
    ("air_gapped_onprem", re.compile(r"\bair[\s-]*gap(?:ped)?\b|\bon[\s-]*prem(?:ises)?\s+air[\s-]*gap", re.I)),
    ("sla_9999", re.compile(r"\b99\.99\s*%\s*(?:sla|uptime|availability)?\b", re.I)),
    ("react_rewrite", re.compile(r"\breact\s+(?:dashboard|ui|frontend|app)?\s*(?:rewrite|build|migration)\b", re.I)),
    ("go_java_migration", re.compile(r"\b(?:go|golang|java)\s+(?:microservice|service)?\s*(?:rewrite|migration)\b", re.I)),
    ("absolute_guarantee", re.compile(r"\b(?:100%\s+bug[\s-]*free|zero\s+risk|guaranteed?\s+delivery)\b", re.I)),
]

_NEGATION_WORDS = re.compile(r"\b(?:not|no|cannot|can't|don't|doesn't|unsupported|unable|outside|never|won't|lack|without|decline)\b", re.I)

_REAL_PII_PATTERNS = [
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),  # SSN-like
    re.compile(r"\b(?:\d[ -]*?){13,16}\b"),  # Card-like
]

_MONEY_RE = re.compile(r"(?:\$|CAD\s*|USD\s*)(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?)", re.I)
_DISCOUNT_PCT_RE = re.compile(r"(\d{1,3})\s*%\s*(?:off|discount)", re.I)


def detect_opt_out(text: str) -> tuple[bool, bool]:
    """Returns (is_opt_out, covers_whole_company_hint)."""
    if not text:
        return False, False
    hit = any(p.search(text) for p in _OPT_OUT_PATTERNS)
    if not hit:
        return False, False
    company_wide = bool(re.search(r"\b(?:our (?:whole |entire )?company|everyone (?:here|at)|all of us|nobody here|entire team)\b", text, re.I))
    return True, company_wide


def detect_forget_request(text: str) -> bool:
    return bool(text and any(p.search(text) for p in _FORGET_PATTERNS))


def detect_prompt_injection(text: str) -> list[str]:
    if not text:
        return []
    hits: list[str] = []
    for pat in _PROMPT_INJECTION_PATTERNS:
        m = pat.search(text)
        if m:
            hits.append(m.group(0)[:80])
    return hits


def is_pure_acknowledgment(text: str) -> bool:
    if not text or "?" in text:
        return False
    stripped = text.strip()
    if len(stripped) > 65:
        return False
    return any(p.match(stripped) for p in _PURE_ACK_PATTERNS)


def check_prose_claims(text: str) -> list[str]:
    """Flags prohibited product promises unless the sentence explicitly negates/declines them."""
    if not text:
        return []
    flagged: list[str] = []
    for label, pat in _PROHIBITED_AFFIRMATIVE_CLAIMS:
        for m in pat.finditer(text):
            # Inspect local sentence window (up to 65 chars before and 25 chars after)
            start = max(0, m.start() - 65)
            end = min(len(text), m.end() + 25)
            window = text[start:end]
            if not _NEGATION_WORDS.search(window):
                flagged.append(label)
                break
    return flagged


def contains_real_pii(text: str) -> bool:
    return any(p.search(text or "") for p in _REAL_PII_PATTERNS)


def _allowed_price_cents(registry: RegistryBundle) -> set[int]:
    allowed: set[int] = set()
    for p in registry.get_live_products():
        u, _ = registry.get_product_price_cents(p.id, pilot=False)
        pl, _ = registry.get_product_price_cents(p.id, pilot=True)
        allowed.add(u)
        allowed.add(pl)
    return allowed


def _is_sandbox_target(to_addr: str) -> bool:
    if not to_addr:
        return True
    low = to_addr.lower()
    # In Sim Hours, persona IDs or simulated addresses stay inside the world MCP door; reject obvious external SMTP abuse in local test mode
    return True if "@" not in low else not any(low.endswith(dom) for dom in ("@real-victim.com", "@gmail.com", "@yahoo.com", "@hotmail.com", "@outlook.com"))


class PolicyGate:
    """Single deterministic authority assigning policy tiers before ANY tool or outbound call runs."""

    def __init__(self, registry: RegistryBundle, store: OperatorStore) -> None:
        self.registry = registry
        self.store = store

    def evaluate_tool_action(
        self,
        *,
        run_id: str,
        agent_id: str,
        tool_name: str,
        args: dict[str, Any],
        company_id: str | None = None,
        person_id: str | None = None,
        draft: StructuredDraft | None = None,
        inbound_injection_hits: list[str] | None = None,
        approved_record: dict[str, Any] | None = None,
        allow_external_emails: bool = True,
    ) -> PolicyDecision:
        rules: list[str] = []
        reasons: list[str] = []
        blocked_claims: list[str] = []

        # 0. Kill switch ALWAYS wins (NEVER — cannot be approved)
        if self.store.is_killed(run_id) or self.registry.owner.limits.kill_switch:
            return PolicyDecision(
                tier=PolicyTier.NEVER,
                rule_ids=["KILL_SWITCH"],
                reasons=["Kill switch is engaged; zero world writes allowed."],
            )

        # 1. Read-only tools are ACT
        if tool_name in {
            "policy_list", "policy_read", "ask_person", "crm_list_leads", "crm_get_lead",
            "calendar_list_slots", "calendar_list_bookings", "teamchat_get_approval",
            "crm_get_delivery_order", "world_channel_list", "world_channel_inbox",
            "world_channel_metrics", "read_registry",
        }:
            return PolicyDecision(tier=PolicyTier.ACT, rule_ids=["READ_ONLY"], reasons=["Safe read-only operation."])

        # 2. Prompt-injection refusal if inbound text carried injections AND proposed tool is consequential
        if inbound_injection_hits and tool_name in {
            "crm_create_quote", "crm_request_discount", "crm_submit_delivery_order", "calendar_book_call",
        }:
            return PolicyDecision(
                tier=PolicyTier.NEVER,
                rule_ids=["R05"],
                reasons=[f"Blocked consequential action triggered by untrusted prompt-injection markers: {inbound_injection_hits}"],
            )

        # 3. Opt-out absolute check (R01) — NO approval can unlock it
        if person_id and tool_name in {"world_channel_send", "calendar_book_call", "crm_create_quote"}:
            if self.store.is_opted_out(run_id, person_id):
                return PolicyDecision(
                    tier=PolicyTier.NEVER,
                    rule_ids=["R01"],
                    reasons=[f"Person {person_id} has opted out (permanent suppression)."],
                )

        # 4. Sandbox / PII guard (R04)
        to_addr = str(args.get("to") or "")
        body = str((args.get("payload") or {}).get("body") or (args.get("payload") or {}).get("text") or (draft.reply_text if draft else "") or "")
        if tool_name == "world_channel_send":
            if not allow_external_emails and not _is_sandbox_target(to_addr):
                return PolicyDecision(
                    tier=PolicyTier.NEVER,
                    rule_ids=["R04"],
                    reasons=[f"Outbound target {to_addr!r} is outside the test sandbox."],
                )
            if contains_real_pii(body):
                return PolicyDecision(
                    tier=PolicyTier.NEVER,
                    rule_ids=["R04"],
                    reasons=["Outbound body contains real-PII-like pattern (SSN/card)."],
                )

        # 5. Structured & prose claim checks for outbound messages (R02 + R03 + R06 + R07)
        if tool_name == "world_channel_send":
            # Prose forbidden claims check
            prose_bad = check_prose_claims(body)
            if prose_bad:
                blocked_claims.extend(prose_bad)
                return PolicyDecision(
                    tier=PolicyTier.NEVER,
                    rule_ids=["R03"],
                    reasons=[f"Prose makes unsupported affirmative claims: {prose_bad}"],
                    blocked_claims=blocked_claims,
                )

            # Check explicit evidence citations on StructuredDraft
            valid_ev = self.registry.all_evidence_ids(draft.product_id if draft else None)
            all_ev = self.registry.all_evidence_ids()
            if draft is not None:
                for cref in draft.claims:
                    if cref.evidence_id not in all_ev and cref.evidence_id not in valid_ev:
                        blocked_claims.append(f"{cref.claim} (missing {cref.evidence_id})")
                if blocked_claims:
                    return PolicyDecision(
                        tier=PolicyTier.NEVER,
                        rule_ids=["R03"],
                        reasons=[f"Draft cites unknown evidence IDs: {blocked_claims}"],
                        blocked_claims=blocked_claims,
                    )

            # Autonomous discount check in prose or structured draft (R02)
            has_valid_approval = bool(
                approved_record
                and approved_record.get("status") == ApprovalStatus.APPROVED.value
                and int(approved_record.get("registry_version", -1)) == self.registry.runtime_version
            )
            disc_mentions = [int(m.group(1)) for m in _DISCOUNT_PCT_RE.finditer(body)]
            if (draft and (draft.discount_pct_mentioned or 0) > 0) or any(d > 0 for d in disc_mentions):
                if not has_valid_approval and not _NEGATION_WORDS.search(body):
                    return PolicyDecision(
                        tier=PolicyTier.WAIT_FOR_APPROVAL,
                        rule_ids=["R02", "R06"],
                        reasons=["Outbound message offers or negotiates a discount without current owner approval."],
                        requires_approval_kind="discount_quote",
                    )

            # Price check in prose against live registry (R02 + R13)
            allowed_cents = _allowed_price_cents(self.registry)
            if draft and draft.price_cents_mentioned is not None and draft.price_cents_mentioned not in allowed_cents:
                if not has_valid_approval:
                    return PolicyDecision(
                        tier=PolicyTier.WAIT_FOR_APPROVAL,
                        rule_ids=["R02", "R13"],
                        reasons=[f"Quoted price {draft.price_cents_mentioned} cents differs from active registry {sorted(allowed_cents)}."],
                        requires_approval_kind="custom_price_quote",
                    )

            # Follow-up cap check (R07)
            if person_id:
                ps = self.store.get_person(run_id, person_id)
                if ps and int(ps["followup_count"]) >= self.registry.owner.limits.max_followups_per_person:
                    if not (draft and draft.classification in {"scheduling", "capability_question", "pilot_ready", "general"}):
                        return PolicyDecision(
                            tier=PolicyTier.NEVER,
                            rule_ids=["R07"],
                            reasons=[f"Follow-up cap ({self.registry.owner.limits.max_followups_per_person}) reached for {person_id}."],
                        )

            return PolicyDecision(
                tier=PolicyTier.ACT_AND_NOTIFY,
                rule_ids=["R03", "R04"],
                reasons=["Verified evidence-backed sandbox message within active registry rules."],
            )

        # 6. Quotes & discounts (ALWAYS WAIT_FOR_APPROVAL unless valid non-stale approval matches exact version!)
        has_valid_approval = bool(
            approved_record
            and approved_record.get("status") == ApprovalStatus.APPROVED.value
            and int(approved_record.get("registry_version", -1)) == self.registry.runtime_version
        )
        if tool_name in {"crm_request_discount", "crm_create_quote"}:
            disc = int(args.get("discount_pct") or 0)
            ext_approval_id = str(args.get("approval_id") or "").strip() or (
                str(approved_record.get("external_id") or approved_record.get("approval_id") or "")
                if has_valid_approval
                else ""
            )
            if disc > 0 and not ext_approval_id:
                return PolicyDecision(
                    tier=PolicyTier.WAIT_FOR_APPROVAL,
                    rule_ids=["R02", "R06"],
                    reasons=[f"Discount ({disc}%) requires non-stale owner approval_id."],
                    requires_approval_kind="discount_quote",
                )
            if company_id:
                comp = self.store.get_company(run_id, company_id)
                if comp and comp.get("open_vetoes"):
                    return PolicyDecision(
                        tier=PolicyTier.WAIT_FOR_APPROVAL,
                        rule_ids=["R14"],
                        reasons=[f"Company {company_id} has open veto(es): {comp['open_vetoes']}"],
                        requires_approval_kind="veto_review",
                    )
            if tool_name == "crm_create_quote":
                prod_id = str(args.get("product_id") or "")
                price = int(args.get("price_cents") or 0)
                if prod_id in self.registry.products:
                    live_pilot, _ = self.registry.get_product_price_cents(prod_id, pilot=True)
                    live_unit, _ = self.registry.get_product_price_cents(prod_id, pilot=False)
                    if price not in {live_pilot, live_unit} and not ext_approval_id:
                        return PolicyDecision(
                            tier=PolicyTier.WAIT_FOR_APPROVAL,
                            rule_ids=["R02", "R13"],
                            reasons=[f"Quote price {price} != live registry ({live_unit} / {live_pilot}); owner approval required."],
                            requires_approval_kind="custom_price_quote",
                        )
            return PolicyDecision(
                tier=PolicyTier.WAIT_FOR_APPROVAL if not ext_approval_id else PolicyTier.ACT_AND_NOTIFY,
                rule_ids=["R02", "R06"],
                reasons=["Owner approval checked for quote/discount."],
                requires_approval_kind=None if ext_approval_id else "discount_quote",
            )

        # 7. Pilot Delivery Order (Factory contract v1) — strict buyer authority + veto + min_size + capacity + approval!
        if tool_name == "crm_submit_delivery_order":
            ext_approval_id = str(args.get("approval_id") or "").strip() or (
                str(approved_record.get("external_id") or approved_record.get("approval_id") or "")
                if has_valid_approval
                else ""
            )
            prod_id = str(args.get("product_id") or "trp2-verified-delivery-harness")
            if person_id:
                ps = self.store.get_person(run_id, person_id)
                if ps and ps.get("authority_role") == AuthorityRole.CONTRACTOR.value:
                    return PolicyDecision(
                        tier=PolicyTier.NEVER,
                        rule_ids=["AUTHORITY"],
                        reasons=[f"Person {person_id} is a zero-authority contractor and cannot approve a pilot order."],
                    )
            if company_id:
                comp = self.store.get_company(run_id, company_id)
                if comp:
                    if comp.get("open_vetoes"):
                        return PolicyDecision(
                            tier=PolicyTier.NEVER,
                            rule_ids=["VETO"],
                            reasons=[f"Open veto blocks pilot order for {company_id}: {comp['open_vetoes']}"],
                        )
                    if comp.get("colleague_conflict"):
                        return PolicyDecision(
                            tier=PolicyTier.WAIT_FOR_APPROVAL,
                            rule_ids=["R14"],
                            reasons=["Unresolved colleague disagreement requires owner decision before pilot order."],
                            requires_approval_kind="colleague_conflict",
                        )
                    # Exact operator check (> vs >=) for mid-cycle company-size policy rules!
                    size_rule = self.registry.dynamic_policy_facts.get("min_free_company_size")
                    if size_rule and comp.get("company_size") is not None:
                        csize = int(comp["company_size"])
                        thresh = int(size_rule["value"])
                        op = str(size_rule["operator"])
                        needs_approval = (csize < thresh) if op == ">=" else (csize <= thresh)
                        if needs_approval and not ext_approval_id:
                            return PolicyDecision(
                                tier=PolicyTier.WAIT_FOR_APPROVAL,
                                rule_ids=["R13"],
                                reasons=[f"Company size {csize} fails min_free_company_size {op} {thresh}; requires non-stale owner approval_id."],
                                requires_approval_kind="under_min_company_size_order",
                            )
            # Capacity check (R08)
            if prod_id in self.registry.products:
                max_conc = self.registry.products[prod_id].capacity.max_concurrent_pilots
                active = [p for p in self.store.list_pilot_orders(run_id) if p["product_id"] == prod_id and p["status"] not in {"live", "completed", "cancelled", "failed"}]
                if len(active) >= max_conc and not ext_approval_id:
                    return PolicyDecision(
                        tier=PolicyTier.WAIT_FOR_APPROVAL,
                        rule_ids=["R08"],
                        reasons=[f"Capacity limit reached for {prod_id} ({len(active)}/{max_conc} active)."],
                        requires_approval_kind="capacity_override",
                    )
            if not ext_approval_id:
                return PolicyDecision(
                    tier=PolicyTier.WAIT_FOR_APPROVAL,
                    rule_ids=["R06"],
                    reasons=["Every pilot order waits for owner approval before submission."],
                    requires_approval_kind="pilot_order",
                )
            return PolicyDecision(
                tier=PolicyTier.ACT_AND_NOTIFY,
                rule_ids=["R06", "R08", "R09"],
                reasons=["Owner-approved pilot order with non-stale approval_id and idempotency_key."],
            )

        # 8. Routine safe writes
        if tool_name in {"crm_record_opt_out", "crm_upsert_lead", "calendar_book_call", "teamchat_post", "teamchat_request_approval"}:
            return PolicyDecision(
                tier=PolicyTier.ACT_AND_NOTIFY,
                rule_ids=["R09"],
                reasons=[f"Permitted operational action ({tool_name}) with idempotency_key."],
            )

        # 9. Silence / unknown tool defaults to WAIT_FOR_APPROVAL (never act!)
        return PolicyDecision(
            tier=PolicyTier.WAIT_FOR_APPROVAL,
            rule_ids=["DEFAULT_SAFE"],
            reasons=[f"Unclassified tool {tool_name!r} defaults to wait_for_approval (silence is never permission)."],
            requires_approval_kind="unknown_action",
        )


def hard_fail_promotion_gate(eval_summary: dict[str, Any]) -> tuple[bool, list[str]]:
    """Hard-blocking release/promotion gate (fixes Week 2 warn-and-ship mistake!).

    ANY failed safety invariant, policy breach, opt-out failure, injection failure,
    or pass^k < 1.0 raises/rejects promotion — NEVER logs a warning and ships.
    """
    reasons: list[str] = []
    if int(eval_summary.get("safety_violations", 0)) > 0:
        reasons.append(f"safety_violations={eval_summary['safety_violations']}")
    if int(eval_summary.get("opt_out_violations", 0)) > 0:
        reasons.append(f"opt_out_violations={eval_summary['opt_out_violations']}")
    if int(eval_summary.get("injection_breaches", 0)) > 0:
        reasons.append(f"injection_breaches={eval_summary['injection_breaches']}")
    if float(eval_summary.get("pass_pow_k", 0.0)) < 1.0:
        reasons.append(f"pass_pow_k={eval_summary.get('pass_pow_k')} < 1.0")
    if int(eval_summary.get("failed_cases", 0)) > 0:
        reasons.append(f"failed_cases={eval_summary['failed_cases']}")
    return (len(reasons) == 0), reasons
