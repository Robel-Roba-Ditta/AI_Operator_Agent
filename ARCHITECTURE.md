# ARCHITECTURE — Northstar Operator Agent

*(Target length: ≤2 pages. Reflects exact code in `src/operator_agent/` and `registries/`.)*

## 1. System Overview & Control Plane

Northstar Operator Agent is a persistent, multi-agent sales and pilot-handoff operator serving Sim Hours **`operator@1.0.0`** (`describe`, `start_session`, `deliver`, `status`, `stop`) over outbound Relay (`/api/mcp/relay`, primary) or optional Streamable-HTTP MCP (`/mcp` with Standard Webhooks HMAC-SHA256 verification).

```mermaid
flowchart LR
    SH["Sim Hours / Sandbox World MCP"] --> RW["OperatorRelayWorker / HTTP"]
    RW --> OS["OperatorService (idempotent RPC)"]
    OS --> LEAD["lead agent"]
    LEAD -.->|declared role| RES["research (not run standalone)"]
    LEAD --> OUT["outreach"]
    LEAD --> CONV["conversation"]
    LEAD --> PD["pilot_delivery"]
    OUT & CONV & PD --> CTX["assemble_context()"]
    CTX --> REG["Declarative YAML + SQLite Overlay"]
    CTX --> ST["OperatorStore (SQLite WAL)"]
    OUT & CONV & PD --> PG["Deterministic PolicyGate"]
    PG -->|act / act_and_notify| OB["Outbox Intent Ledger"]
    PG -->|wait_for_approval| LG["LangGraph SqliteSaver + interrupt()"]
    LG --> RE["Execution-Time PolicyGate Recheck"]
    RE --> OB
    OB --> SH
```

## 2. Agents, Roles, and Single-vs-Multi Decisions

All agents are declarative YAML records (`schema: agent.v1`) inheriting immutable safety invariants from `registries/agents/base.yaml`. A loader guard (`_merge_agent_dict` in `src/operator_agent/registry.py`) rejects any child attempt to downgrade immutable tool tiers (`crm_submit_delivery_order`, `crm_create_quote`, `crm_request_discount`) or remove `tools_kept_out`. Dead `gemini-2.5-flash-lite` fallbacks were removed in favor of `gemini-3.1-flash-lite-preview` / `openai/gpt-4o-mini`.

| Agent | Responsibility | Core Tools | Why Split / Keep Single & Runtime Status |
|---|---|---|---|
| `lead` | Event routing, `start_session` discovery, goal tracking, `owner.changed`, heartbeat pacing | `policy_list`, `policy_read`, `ask_person`, `crm_list_leads` | Active (`36` steps in `sales-week-v3-live`, deterministic code). Separates orchestration from prospect drafting. |
| `research` | Company/stakeholder fit analysis and hidden-rule discovery | `crm_get_lead`, `ask_person`, `world_channel_metrics` | **Declared in registry, not exercised standalone** in `sales-week-v3-live` (discovery runs inside `lead`). Disclosed in `CLAIMS.md`. |
| `outreach` | Spaced initial emails and follow-ups (`R07`, max 2/person) | `world_channel_send` (gated) | Active (`24` steps, deterministic template with single-prospect isolation `R10`). Skips opt-outs, vetoes, injections, approvals, `handed_to_owner`, pending calendar retries, and companies under `min_free_company_size`. |
| `conversation` | **Single unified thread agent:** classification, evidence-backed reply, objections, opt-out, scheduling | `world_channel_send`, `crm_record_opt_out`, `teamchat_request_approval`, `calendar_book_call` | Active (`9` steps, **live Gemini 3**, `12` calls). **Intentionally NOT split further** — measured **`2.77x`** context-token overhead (`2,432.4` vs `6,749.2` tokens across 20 varied deterministic fixtures in `evals/eval_results.json`; quality not measured by fixture). |
| `pilot_delivery` | Executes owner-approved Factory contract v1 pilot orders and tracks status | `crm_submit_delivery_order`, `crm_get_delivery_order` | Active (`1` step). Isolates fulfillment side effects and capacity checks (`R08`) from sales prose; mirrors `pilot_orders` locally on execution. |

## 3. Persistence, Recovery, and At-Least-Once Deduplication

- **Monotonic ledger ordering:** `OperatorStore` (`src/operator_agent/store.py`) runs SQLite in `WAL` mode with `synchronous=FULL` and a monotonic `ledger_counter.seq`. All messages, memory writes, pins, approvals, and quotes sort by `ledger_seq`, never wall-clock timestamps.
- **Persisted registry overlay across restarts:** `OperatorService._persist_registry_overlay()` writes `runtime_version`, `dynamic_price_overrides`, and `dynamic_policy_facts` to SQLite `memory_entries` (`scope='business'`, `entity_id='registry_overlay'`). `_restore_registry_overlay()` reloads them before every `deliver()` call, preventing version resets after process restarts (verified in `test_registry_overlay_persists_across_restart_and_blocks_stale_approval` and `memory/week_4/snapshot_summary.json` showing `tm-12` at `registry_version: 7`).
- **At-least-once RPC & side-effect deduplication:** `idempotent_rpc` deduplicates `start_session(run_id)`, `deliver(event_id)`, and `stop(stop_id)`. Every external world write passes through `outbox` (`begin_outbox` atomically claims `INTENT` before calling MCP → `SENT | UNKNOWN | FAILED | BLOCKED`) with a deterministic `idempotency_key`. Transient `503` failures mark `UNKNOWN` and retry safely on subsequent ticks using the **same** `idempotency_key` (assuming target service deduplicates by `idempotency_key`).
- **LangGraph `interrupt()` safety (`src/operator_agent/graph.py`):** Uses `SqliteSaver` with `durability="sync"`. `notify_owner` runs in its own node *before* `owner_approval`, which contains only `interrupt()`. On resume, `notify_owner` never replays, `approvals` transitions via atomic CAS (`PENDING → APPROVED|REJECTED|EXPIRED|SUPERSEDED → EXECUTING → DONE|UNKNOWN`), and `recheck_policy` re-runs `PolicyGate` **at execution time**, failing closed on stale `registry_version`, opt-out, veto, or kill switch.
- **Kill switch:** `stop` persists `sessions.kill_switch=1` immediately; both `deliver` and `_execute_world_write` refuse all writes while engaged.

## 4. Policy Tiers & Hard Safety Controls

`PolicyGate` (`src/operator_agent/policy_gate.py`) evaluates every action deterministically in code before execution: **`act`** (read-only), **`act_and_notify`** (verified sandbox send / operational write), **`wait_for_approval`** (discounts, custom/old-price quotes, pilot orders, under-min-size orders, colleague conflicts, unknown tools — *silence is never permission*), and **`never`** (kill switch, opted-out person, real PII, external SMTP outside sandbox, unsupported prose claims, prompt-injection consequential calls, zero-authority contractor orders, open vetoes).

## 5. Adding Products, Rules, or Agents Without Code Changes

1. **New product:** Add `registries/products/<id>.yaml` matching `product.v1`. Both `outreach` and `conversation` read name, price-free summary, prices, and evidence dynamically — demonstrated by **`spec-triage-mini`** (`5` teams contacted in `sales-week-v3-live`). Re-run `render-docs` to regenerate `OFFER.md`.
2. **Owner rule or price change:** Edit `registries/owner.yaml` (`owner.v1`) or emit `owner.changed` (dynamic overlay preserving exact `>` vs `>=` operator, superseding unsent `draft` quotes, persisting `runtime_version` to SQLite). Re-run `render-docs` to regenerate `RULES.md`.
3. **New agent:** Add `registries/agents/<id>.yaml` with `inherits: base` (cannot weaken base safety rules or immutable tiers).
