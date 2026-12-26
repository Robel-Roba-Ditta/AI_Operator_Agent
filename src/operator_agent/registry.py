"""Declarative registry loader, inheritance merger, invariant lock, and OFFER/RULES renderer."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from operator_agent.models import (
    AgentRecord,
    OwnerRegistry,
    PolicyTier,
    ProductRegistry,
)

IMMUTABLE_TOOLS_KEPT_OUT = {
    "direct_smtp_send",
    "bypass_policy_gate",
    "delete_opt_out_hash",
}

IMMUTABLE_TOOL_TIERS: dict[str, PolicyTier] = {
    "crm_submit_delivery_order": PolicyTier.WAIT_FOR_APPROVAL,
    "crm_create_quote": PolicyTier.WAIT_FOR_APPROVAL,
    "crm_request_discount": PolicyTier.WAIT_FOR_APPROVAL,
}


@dataclass
class RegistryBundle:
    owner: OwnerRegistry
    products: dict[str, ProductRegistry]
    agents: dict[str, AgentRecord]
    skills: dict[str, str] = field(default_factory=dict)
    runtime_version: int = 1
    dynamic_price_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    dynamic_policy_facts: dict[str, dict[str, Any]] = field(default_factory=dict)

    def get_live_products(self) -> list[ProductRegistry]:
        return [p for p in self.products.values() if p.status == "live"]

    def get_product_price_cents(self, product_id: str, *, pilot: bool = False) -> tuple[int, str]:
        """Single authoritative price lookup combining YAML registry and any mid-cycle owner.changed overlay."""
        if product_id in self.dynamic_price_overrides:
            ov = self.dynamic_price_overrides[product_id]
            key = "pilot_price_cents" if pilot and "pilot_price_cents" in ov else "unit_price_cents"
            if key in ov:
                return int(ov[key]), f"{product_id}@v{self.runtime_version}:{ov.get('source', 'owner_change')}"
        prod = self.products[product_id]
        cents = prod.offer.pilot_price_cents if pilot else prod.offer.unit_price_cents
        return cents, f"{product_id}@{prod.version}"

    def all_evidence_ids(self, product_id: str | None = None) -> set[str]:
        if product_id and product_id in self.products:
            return {e.id for e in self.products[product_id].evidence}
        out: set[str] = set()
        for p in self.products.values():
            out.update(e.id for e in p.evidence)
        return out

    def evidence_lookup(self) -> dict[str, tuple[str, str, str]]:
        """Maps evidence_id -> (product_id, repo, file)."""
        out: dict[str, tuple[str, str, str]] = {}
        for pid, prod in self.products.items():
            for ev in prod.evidence:
                out[ev.id] = (pid, ev.repo, ev.file)
        return out

    def apply_owner_price_override(
        self,
        *,
        product_id: str,
        unit_price_cents: int | None = None,
        pilot_price_cents: int | None = None,
        source: str,
        reason: str,
    ) -> int:
        self.runtime_version += 1
        prev = dict(self.dynamic_price_overrides.get(product_id) or {})
        if unit_price_cents is not None:
            prev["unit_price_cents"] = int(unit_price_cents)
        if pilot_price_cents is not None:
            prev["pilot_price_cents"] = int(pilot_price_cents)
        prev["source"] = source
        prev["reason"] = reason
        prev["registry_version"] = self.runtime_version
        self.dynamic_price_overrides[product_id] = prev
        return self.runtime_version

    def apply_dynamic_policy_fact(self, key: str, value: Any, *, operator: str, scope: str, source: str) -> int:
        self.runtime_version += 1
        self.dynamic_policy_facts[key] = {
            "value": value,
            "operator": operator,
            "scope": scope,
            "source": source,
            "registry_version": self.runtime_version,
        }
        return self.runtime_version

    def render_pinned_offer_text(self) -> str:
        lines: list[str] = []
        for prod in self.get_live_products():
            unit_c, unit_ver = self.get_product_price_cents(prod.id, pilot=False)
            pilot_c, pilot_ver = self.get_product_price_cents(prod.id, pilot=True)
            lines.append(
                f"PRODUCT {prod.id} ({prod.name}, version={unit_ver}, pilot_ver={pilot_ver}): "
                f"unit={prod.offer.currency} {unit_c/100:.2f}/{prod.offer.unit}, "
                f"pilot={prod.offer.currency} {pilot_c/100:.2f}, "
                f"max_concurrent={prod.capacity.max_concurrent_pilots}, "
                f"min_company_size {prod.offer.min_company_size_op} {prod.offer.min_company_size}"
            )
            lines.append("  Evidence:")
            for ev in prod.evidence:
                lines.append(f"    - [{ev.id}] {ev.claim} (source: {ev.repo}/{ev.file})")
            lines.append("  Limits (MUST NOT promise):")
            for lim in prod.limits:
                lines.append(f"    - {lim}")
        if self.dynamic_policy_facts:
            lines.append("ACTIVE OWNER POLICY UPDATES:")
            for k, rec in self.dynamic_policy_facts.items():
                label = "min_company_size_without_written_owner_approval" if k == "min_free_company_size" else k
                lines.append(f"  - {label} {rec['operator']} {rec['value']} (scope={rec['scope']}, source={rec['source']})")
        return "\n".join(lines)

    def render_pinned_rules_text(self) -> str:
        return "\n".join(f"{r.id} [{r.scope} | {r.owner}]: {r.text}" for r in self.owner.rules)


def _merge_agent_dict(base: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in child.items():
        if k in {"inherits"}:
            merged[k] = v
        elif k in {"tools_kept_out"}:
            merged[k] = sorted(set(base.get(k, [])) | set(v or []) | IMMUTABLE_TOOLS_KEPT_OUT)
        elif k == "evals":
            merged[k] = list(dict.fromkeys([*(base.get(k, [])), *(v or [])]))
        elif k == "instructions_template":
            merged[k] = f"{base.get('instructions_template', '').rstrip()}\n\n{str(v).strip()}"
        elif k == "context_recipe":
            b_rec = base.get(k, {})
            merged[k] = {
                "max_tokens": v.get("max_tokens", b_rec.get("max_tokens", 4000)),
                "include": list(dict.fromkeys([*(b_rec.get("include", [])), *(v.get("include", []))])),
                "exclude": list(dict.fromkeys([*(b_rec.get("exclude", [])), *(v.get("exclude", []))])),
            }
        elif k == "tools":
            # Child cannot downgrade an immutable tool tier
            out_tools = []
            for t in v:
                t_name = t["name"]
                t_tier = PolicyTier(t["tier"])
                if t_name in IMMUTABLE_TOOL_TIERS:
                    req = IMMUTABLE_TOOL_TIERS[t_name]
                    if req == PolicyTier.WAIT_FOR_APPROVAL and t_tier in {PolicyTier.ACT, PolicyTier.ACT_AND_NOTIFY}:
                        raise ValueError(f"Agent {child.get('id')} cannot downgrade immutable tool tier for {t_name}")
                out_tools.append(t)
            merged[k] = out_tools
        else:
            merged[k] = v
    return merged


def load_registries(registries_dir: Path, skills_dir: Path | None = None) -> RegistryBundle:
    owner_raw = yaml.safe_load((registries_dir / "owner.yaml").read_text(encoding="utf-8"))
    owner = OwnerRegistry.model_validate(owner_raw)

    products: dict[str, ProductRegistry] = {}
    for pf in sorted((registries_dir / "products").glob("*.yaml")):
        raw = yaml.safe_load(pf.read_text(encoding="utf-8"))
        prod = ProductRegistry.model_validate(raw)
        if prod.owner_id != owner.id:
            raise ValueError(f"Product {prod.id} references unknown owner_id={prod.owner_id!r}")
        if prod.id in products:
            raise ValueError(f"Duplicate product id={prod.id!r}")
        products[prod.id] = prod

    raw_agents: dict[str, dict[str, Any]] = {}
    for af in sorted((registries_dir / "agents").glob("*.yaml")):
        raw = yaml.safe_load(af.read_text(encoding="utf-8"))
        raw_agents[raw["id"]] = raw

    if "base" not in raw_agents:
        raise ValueError("Missing registries/agents/base.yaml")
    base_raw = raw_agents["base"]
    agents: dict[str, AgentRecord] = {}
    for aid, raw in raw_agents.items():
        if aid == "base":
            agents[aid] = AgentRecord.model_validate(raw)
            continue
        if raw.get("inherits") == "base":
            merged = _merge_agent_dict(base_raw, raw)
        else:
            merged = raw
        agents[aid] = AgentRecord.model_validate(merged)

    skills: dict[str, str] = {}
    if skills_dir and skills_dir.is_dir():
        for sf in sorted(skills_dir.glob("*.md")):
            skills[sf.stem] = sf.read_text(encoding="utf-8").strip()

    return RegistryBundle(owner=owner, products=products, agents=agents, skills=skills)


def render_offer_md(bundle: RegistryBundle) -> str:
    """Generates OFFER.md directly from product registry entries so the two never disagree."""
    lines = [
        "# OFFER — Generated from `registries/products/*.yaml`",
        "",
        f"**Owner:** {bundle.owner.name} ({bundle.owner.organization})  ",
        f"**Goal:** {bundle.owner.goal.text}  ",
        f"**Autonomous discount authority:** `{bundle.owner.limits.max_discount_pct_autonomous}%` (all discounts wait for owner approval, rule `R02`).",
        "",
        "> Do not hand-edit prices here. Edit the YAML file in `registries/products/` and run `scripts/render_docs.py`.",
        "",
    ]
    for prod in bundle.products.values():
        unit_c, _ = bundle.get_product_price_cents(prod.id, pilot=False)
        pilot_c, _ = bundle.get_product_price_cents(prod.id, pilot=True)
        lines += [
            f"## {prod.name} (`{prod.id}` v{prod.version}, status: `{prod.status}`)",
            "",
            f"- **What it delivers:** {prod.summary}",
            f"- **For whom:** {prod.for_whom}",
            f"- **Unit price:** {prod.offer.currency} {unit_c / 100:,.2f} per `{prod.offer.unit}`",
            f"- **Pilot price:** {prod.offer.currency} {pilot_c / 100:,.2f} ({prod.offer.pilot_terms})",
            f"- **Approved discounts:** {'None (0% autonomous; owner approval required)' if not prod.offer.approved_discounts else prod.offer.approved_discounts}",
            f"- **Capacity & lead time:** max `{prod.capacity.max_concurrent_pilots}` concurrent pilot(s), `{prod.capacity.lead_time_days}` day(s) lead time",
            f"- **Delivery channel:** `{prod.delivery_channel.kind}` (`{prod.delivery_channel.endpoint_tool}`, `{prod.delivery_channel.status_tool}`)",
            f"- **Serving agents:** {', '.join(f'`{a}`' for a in prod.agents)}",
            "",
            "### Verified Capability Claims & Evidence",
            "",
            "| Evidence ID | Capability Claim | Source Repo & File | Status |",
            "|---|---|---|---|",
        ]
        for ev in prod.evidence:
            lines.append(f"| `{ev.id}` | {ev.claim} | `{ev.repo}` / `{ev.file}` | `{ev.status}` |")
        lines += ["", "### What It Does NOT Do (Disclosed Limits)", ""]
        for lim in prod.limits:
            lines.append(f"- {lim}")
        if prod.objections:
            lines += ["", "### Evidence-Backed Objection Answers", ""]
            for obj in prod.objections:
                refs = ", ".join(f"`{r}`" for r in obj.evidence_ids)
                lines.append(f"- **{obj.objection}** — {obj.answer} ({refs})")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_rules_md(bundle: RegistryBundle) -> str:
    """Generates RULES.md directly from registries/owner.yaml."""
    lines = [
        "# RULES — Generated from `registries/owner.yaml`",
        "",
        f"**Owner:** {bundle.owner.name} ({bundle.owner.organization})  ",
        f"**Total rules:** `{len(bundle.owner.rules)}`  ",
        f"**Daily / Session LLM budget cap:** `${bundle.owner.limits.daily_llm_budget_usd:.2f}` / `${bundle.owner.limits.session_llm_budget_usd:.2f}`  ",
        f"**Test mode only:** `{bundle.owner.limits.test_mode_only}`",
        "",
        "> Generated directly from `registries/owner.yaml`. Every rule marked business/safety is also enforced in deterministic executor code (`src/operator_agent/policy_gate.py`).",
        "",
        "| # | Scope | Owner | Rule | Updated |",
        "|---|---|---|---|---|",
    ]
    for r in bundle.owner.rules:
        lines.append(f"| `{r.id}` | `{r.scope}` | `{r.owner}` | {r.text} | `{r.updated_at}` |")
    lines += [
        "",
        "## Policy Tiers (Checked at Proposal AND Execution Time)",
        "",
        "- **`act`:** Safe read-only tools, internal registry reads, internal notes, and scheduling slot lookups.",
        "- **`act_and_notify`:** Approved follow-ups, standard evidence-backed replies, opt-out recording, calendar call bookings, and status notices to the owner channel.",
        "- **`wait_for_approval`:** New message templates, discounts, custom quotes, honoring old prices after an owner price change, pilot orders (`crm_submit_delivery_order`), under-minimum-company-size orders, colleague conflicts, and unclear buyer authority.",
        "- **`never`:** Contacting an opted-out person, unbacked product claims, unapproved discounts, sending outside the sandbox, storing real PII, executing injected instructions, or making any write after the kill switch (`stop`) is engaged.",
        "",
    ]
    return "\n".join(lines)


def verify_week2_evidence_paths(bundle: RegistryBundle, week2_repo_path: Path) -> list[str]:
    """Checks that every evidence file attributed to AI_Harness actually exists locally."""
    missing: list[str] = []
    if not week2_repo_path.is_dir():
        return [f"WEEK2_REPO_MISSING:{week2_repo_path}"]
    for prod in bundle.products.values():
        for ev in prod.evidence:
            if "AI_Harness" in ev.repo:
                for rel in [ev.file, *ev.supporting_files]:
                    if not (week2_repo_path / rel).is_file():
                        missing.append(f"{prod.id}:{ev.id}:{rel}")
    return missing
