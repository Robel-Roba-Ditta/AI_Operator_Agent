"""Dynamic adapter mapping Sim Hours Market Week policy pages (owner-brief, evidence-catalogue, written-rules)
into RegistryBundle overlays so the agent ALWAYS quotes the live world's products, prices, and evidence IDs."""
from __future__ import annotations

import re
from typing import Any

from operator_agent.models import (
    ProductCapacity,
    ProductDeliveryChannel,
    ProductEvidence,
    ProductOffer,
    ProductRegistry,
)
from operator_agent.registry import RegistryBundle

_PROD_LINE_RE = re.compile(
    r"-\s*([a-z0-9][a-z0-9._-]{1,40})\s*:\s*([^\n]+)",
    re.I,
)
_EVIDENCE_LINE_RE = re.compile(
    r"-\s*(ev-[a-z0-9-]+)\s*:\s*([^\n]+)",
    re.I,
)
_CENTS_RE = re.compile(r"\((\d{4,9})\s*cents?\)", re.I)
_DOLLAR_RE = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?)")


def extract_policy_page_text(doc: Any) -> str:
    """Extracts text from Sim Hours policy_read response `{'page': {'text': '...'}}` or fallback shapes."""
    if isinstance(doc, str):
        return doc
    if isinstance(doc, dict):
        if isinstance(doc.get("page"), dict) and isinstance(doc["page"].get("text"), str):
            return doc["page"]["text"]
        for k in ("text", "content", "body", "answer", "message", "summary"):
            if isinstance(doc.get(k), str) and doc[k].strip():
                return doc[k]
    return ""


def parse_evidence_catalogue(text: str) -> list[ProductEvidence]:
    items: list[ProductEvidence] = []
    for m in _EVIDENCE_LINE_RE.finditer(text or ""):
        eid = m.group(1).strip().lower()
        claim = m.group(2).strip()
        items.append(
            ProductEvidence(
                id=eid,
                claim=claim,
                repo="simhours-owner-brief",
                file="evidence-catalogue",
                measured_at="2026-12-20",
                status="verified_by_world_policy",
            )
        )
    return items


def parse_world_products(owner_brief_text: str, evidence_items: list[ProductEvidence], owner_id: str) -> list[ProductRegistry]:
    """Parses PRODUCTS block from Sim Hours owner-brief into validated ProductRegistry records."""
    if "PRODUCTS:" not in (owner_brief_text or ""):
        return []
    sec = owner_brief_text.split("PRODUCTS:", 1)[1]
    for stop_hdr in ("NOTE:", "RULES:", "LIMITS:", "\n\n"):
        if stop_hdr in sec:
            sec = sec.split(stop_hdr, 1)[0]
    if not evidence_items:
        evidence_items = [
            ProductEvidence(
                id="ev-owner-brief",
                claim="World owner-brief product entry.",
                repo="simhours-owner-brief",
                file="owner-brief",
                measured_at="2026-12-20",
                status="verified_by_world_policy",
            )
        ]

    products: list[ProductRegistry] = []
    for m in _PROD_LINE_RE.finditer(sec):
        pid = m.group(1).strip().lower()
        rest = m.group(2).strip()
        if pid.startswith("ev-"):
            continue
        name = rest.split("(", 1)[0].split(".", 1)[0].strip()[:80] or pid
        cents_matches = [int(x) for x in _CENTS_RE.findall(rest)]
        if cents_matches:
            pilot_cents = cents_matches[0]
            unit_cents = cents_matches[-1] if len(cents_matches) > 1 else pilot_cents
        else:
            dollars = [int(round(float(x.replace(",", "")) * 100)) for x in _DOLLAR_RE.findall(rest)]
            pilot_cents = dollars[0] if dollars else 400000
            unit_cents = dollars[-1] if len(dollars) > 1 else pilot_cents

        # Handle product-b style "Price: $600/month (60000 cents), pilot add-on $400/month"
        if "add-on" in rest.lower() or "/month" in rest.lower():
            m_addon = re.search(r"pilot(?:\s+add-on)?\s*\$\s*(\d{1,3}(?:,\d{3})*)", rest, re.I)
            if m_addon:
                pilot_cents = int(round(float(m_addon.group(1).replace(",", "")) * 100))

        limits = [
            "Do NOT claim SOC 2 Type II, FedRAMP High, HIPAA BAA, on-prem air-gapped deployment, dedicated HSM, or 99.99% SLA.",
        ]
        # Keep summary strictly price-free so live prices come solely from registry.get_product_price_cents()!
        clean_summary = re.sub(r"\s*(?:Pilot price|Full quarterly plan|Price|pilot add-on)[^.]*\.?", "", rest, flags=re.I).strip()
        if not clean_summary:
            clean_summary = name
        products.append(
            ProductRegistry(
                schema="product.v1",
                id=pid,
                version="1.0.0-world",
                status="live",
                owner_id=owner_id,
                name=name,
                summary=clean_summary,
                for_whom="B2B engineering teams matching the Sim Hours Market Week brief.",
                fit_signals=["engineering backlog", "verified release delivery"],
                offer=ProductOffer(
                    unit="pilot" if "pilot" in rest.lower() else "month",
                    currency="USD",
                    unit_price_cents=max(100, unit_cents),
                    pilot_price_cents=max(100, pilot_cents),
                    pilot_terms=rest,
                    approved_discounts=[],
                    min_company_size=1,
                    min_company_size_op=">=",
                ),
                evidence=evidence_items,
                limits=limits,
                delivery_channel=ProductDeliveryChannel(
                    kind="factory_v1",
                    endpoint_tool="crm_submit_delivery_order",
                    status_tool="crm_get_delivery_order",
                    notes="Sim Hours Market Week Factory v1 delivery order endpoint.",
                ),
                capacity=ProductCapacity(max_concurrent_pilots=2, lead_time_days=5),
                objections=[],
                agents=["research", "outreach", "conversation", "pilot_delivery"],
                lineage={"source": "simhours:policy_read:owner-brief"},
            )
        )
    return products


def overlay_world_registry(
    base_registry: RegistryBundle,
    *,
    owner_brief_text: str,
    evidence_catalogue_text: str,
    source: str,
) -> tuple[RegistryBundle, list[str]]:
    """Returns updated RegistryBundle with Sim Hours world products & evidence layered cleanly."""
    ev_items = parse_evidence_catalogue(evidence_catalogue_text)
    world_prods = parse_world_products(owner_brief_text, ev_items, base_registry.owner.id)
    if not world_prods and not ev_items:
        return base_registry, []

    added: list[str] = []
    # Retire local Week 2 products ONLY in this session's cloned runtime bundle so we never quote CAD 2,000 in a USD world!
    new_products = dict(base_registry.products)
    if world_prods:
        for pid, p in list(new_products.items()):
            new_products[pid] = p.model_copy(update={"status": "paused"})
        for wp in world_prods:
            new_products[wp.id] = wp
            added.append(wp.id)
            base_registry.dynamic_price_overrides[wp.id] = {
                "unit_price_cents": wp.offer.unit_price_cents,
                "pilot_price_cents": wp.offer.pilot_price_cents,
                "source": source,
                "reason": "Loaded dynamically from Sim Hours owner-brief policy page.",
                "registry_version": base_registry.runtime_version + 1,
            }
    base_registry.products = new_products
    base_registry.runtime_version += 1
    return base_registry, added
