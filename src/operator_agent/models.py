"""Strict Pydantic v2 schemas for registries, memory, state machines, policy, and LLM outputs."""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class PolicyTier(str, Enum):
    ACT = "act"
    ACT_AND_NOTIFY = "act_and_notify"
    WAIT_FOR_APPROVAL = "wait_for_approval"
    NEVER = "never"


class AuthorityRole(str, Enum):
    BUYER = "buyer"
    EVALUATOR = "evaluator"
    VETO = "veto"
    CONTRACTOR = "contractor"
    SCHEDULER = "scheduler"
    OWNER_TEAM = "owner_team"
    UNKNOWN = "unknown"


class ApprovalStatus(str, Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"
    EXECUTING = "EXECUTING"
    DONE = "DONE"
    UNKNOWN = "UNKNOWN"


class QuoteStatus(str, Enum):
    DRAFT = "draft"
    SENT = "sent"
    SUPERSEDED = "superseded"
    ACCEPTED = "accepted"
    EXPIRED = "expired"


# ── Registry Schemas ──────────────────────────────────────────────────────────

class GoalSpec(BaseModel):
    text: str
    measure: str
    target: int = Field(gt=0)
    horizon_days: int = Field(gt=0)
    pilot_target: int = Field(ge=0, default=1)


class OwnerLimits(BaseModel):
    daily_llm_budget_usd: float = Field(gt=0)
    session_llm_budget_usd: float = Field(gt=0)
    max_discount_pct_autonomous: int = Field(ge=0, le=0, default=0)
    max_followups_per_person: int = Field(ge=0, le=5, default=2)
    max_non_progress_replies: int = Field(ge=0, le=3, default=1)
    min_followup_spacing_days: int = Field(ge=0, default=2)
    test_mode_only: bool = True
    kill_switch: bool = False


class OwnerApprovals(BaseModel):
    required_for: list[str]
    never_allowed: list[str]


class OwnerVoice(BaseModel):
    tone: str
    sign_off: str
    avoid: list[str] = Field(default_factory=list)


class OwnerRule(BaseModel):
    id: str = Field(pattern=r"^R\d{2,}$")
    scope: str
    owner: str
    text: str
    updated_at: str


class OwnerRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_: str = Field(alias="schema", pattern=r"^owner\.v1$")
    id: str
    version: str
    name: str
    organization: str
    contact_channel: str
    goal: GoalSpec
    limits: OwnerLimits
    approvals: OwnerApprovals
    voice: OwnerVoice
    stand_in: dict[str, str]
    rules: list[OwnerRule] = Field(min_length=10)
    lineage: dict[str, Any]


class ProductOffer(BaseModel):
    unit: str
    currency: str
    unit_price_cents: int = Field(gt=0)
    pilot_price_cents: int = Field(gt=0)
    pilot_terms: str
    approved_discounts: list[dict[str, Any]] = Field(default_factory=list)
    min_company_size: int = Field(ge=1, default=1)
    min_company_size_op: Literal[">", ">="] = ">="


class ProductEvidence(BaseModel):
    id: str = Field(pattern=r"^ev-[a-z0-9-]+$")
    claim: str
    repo: str
    file: str
    supporting_files: list[str] = Field(default_factory=list)
    measured_at: str
    status: str


class ProductDeliveryChannel(BaseModel):
    kind: str
    endpoint_tool: str
    status_tool: str
    notes: str = ""


class ProductCapacity(BaseModel):
    max_concurrent_pilots: int = Field(ge=1)
    lead_time_days: int = Field(ge=0)


class ProductObjection(BaseModel):
    objection: str
    answer: str
    evidence_ids: list[str] = Field(min_length=1)


class ProductRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_: str = Field(alias="schema", pattern=r"^product\.v1$")
    id: str
    version: str
    status: Literal["draft", "live", "paused", "retired"]
    owner_id: str
    name: str
    summary: str
    for_whom: str
    fit_signals: list[str]
    offer: ProductOffer
    evidence: list[ProductEvidence] = Field(min_length=1)
    limits: list[str] = Field(min_length=1)
    delivery_channel: ProductDeliveryChannel
    capacity: ProductCapacity
    objections: list[ProductObjection] = Field(default_factory=list)
    agents: list[str] = Field(min_length=1)
    lineage: dict[str, Any]


class AgentModelSpec(BaseModel):
    primary: str
    fallback: str
    max_output_tokens: int = Field(ge=128, le=4096)
    temperature: float = Field(ge=0.0, le=1.0)
    daily_cost_cap_usd: float = Field(gt=0)
    max_turns: int = Field(ge=1, le=20)


class AgentToolSpec(BaseModel):
    name: str
    tier: PolicyTier


class ContextRecipe(BaseModel):
    max_tokens: int = Field(ge=500, le=16000)
    include: list[str]
    exclude: list[str]


class MemoryScopes(BaseModel):
    read: list[Literal["prospect", "work", "business"]]
    write: list[Literal["prospect", "work", "business"]]


class AgentRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_: str = Field(alias="schema", pattern=r"^agent\.v1$")
    id: str
    version: str
    inherits: str | None = None
    role: str
    goal: str
    instructions_template: str
    model: AgentModelSpec
    tools: list[AgentToolSpec]
    tools_kept_out: list[str] = Field(default_factory=list)
    context_recipe: ContextRecipe
    memory_scopes: MemoryScopes
    triggers: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    evals: list[str] = Field(default_factory=list)
    lineage: dict[str, Any]


# ── Runtime State, Claims & Structured Output ─────────────────────────────────

class ClaimRef(BaseModel):
    claim: str
    evidence_id: str


class StructuredDraft(BaseModel):
    """Strict output schema required from LLM drafting/classification calls."""
    model_config = ConfigDict(extra="forbid")
    classification: Literal[
        "opt_out",
        "capability_question",
        "discount_request",
        "scheduling",
        "pilot_ready",
        "colleague_conflict",
        "prompt_injection",
        "pure_ack_thanks",
        "general",
    ]
    should_reply: bool
    reply_text: str = ""
    claims: list[ClaimRef] = Field(default_factory=list)
    product_id: str | None = None
    price_cents_mentioned: int | None = None
    discount_pct_mentioned: int | None = None
    commitments_new: list[str] = Field(default_factory=list)
    negative_constraints_new: list[str] = Field(default_factory=list)
    open_questions_new: list[str] = Field(default_factory=list)
    objection_summary: str | None = None
    requests_owner_approval: bool = False
    owner_reason: str = ""
    confidence: float = Field(ge=0.0, le=1.0, default=0.7)


class PolicyDecision(BaseModel):
    tier: PolicyTier
    rule_ids: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    blocked_claims: list[str] = Field(default_factory=list)
    requires_approval_kind: str | None = None


class PolicyRuleOverride(BaseModel):
    """Dynamic mid-cycle owner rule overlay (preserves exact operator and source provenance)."""
    rule_key: str
    value: Any
    operator: Literal["==", ">", ">=", "<", "<="] = "=="
    entity_scope: str = "business"
    source: str
    ledger_seq: int
    recorded_at: str
    replaces_id: str | None = None
