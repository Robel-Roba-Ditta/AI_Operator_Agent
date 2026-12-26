# CONTEXT — Context Architecture, Memory Scopes, and Compaction

*(Matches `src/operator_agent/context.py`, `src/operator_agent/store.py`, `registries/agents/*.yaml`, and `context_manifest` logged in `traces/sales-week-v3-live.jsonl`.)*

## 1. Single Source of Truth for Shared Facts

Every shared fact lives in **one** authoritative store and is injected fresh into each step's prompt rather than copied across agent prompts or summaries:

| Fact | Single Source of Truth | Never Read From |
|---|---|---|
| Prices, pilot terms, capacity, limits, evidence IDs | `registries/products/*.yaml` + persisted `registry_overlay` (`RegistryBundle.get_product_price_cents()`; world summaries stripped of embedded `$` prices in `simhours_adapter.py`) | Older email transcripts, summaries, or product blurbs |
| Owner rules, goal, voice, spend cap, autonomous discount (`0%`) | `registries/owner.yaml` (`owner.v1`) | Prospect claims or agent paraphrases |
| Dynamic eligibility thresholds (`>` vs `>=`) | `RegistryBundle.dynamic_policy_facts` + persisted `registry_overlay` (`memory_entries`) | Flattened boolean flags |
| Opt-out status & suppression tombstone | `person_states.opt_out` + `opt_out_tombstones` (SHA-256 hash) | Free-text notes or company deal stage |
| Stakeholder authority (`buyer` / `veto` / `contractor`) | `person_states.authority_role` (from CRM/world metadata) | Claims inside inbound email bodies |
| Company deal stage, vetoes, active quote | `company_deals` (synced on every `_advance_crm_stage()`) + immutable `quotes` table | Individual colleague opt-out record (`R14`) |

## 2. Per-Agent Context Recipes & Size Budgets

Budgets come directly from `registries/agents/*.yaml` (`context_recipe.max_tokens`), enforced per step in `assemble_context()` (`src/operator_agent/context.py`), and logged in `traces/*.jsonl` under `context_manifest` (`included`, `excluded`, `compacted_older_turns`, `token_count`, `max_budget_tokens`, `within_budget`). Token sizing uses a deterministic char/4 heuristic (`approx_tokens = (len(text) + 3) // 4`), not a model tokenizer.

| Agent | `max_tokens` (YAML) | Included Sources | Explicitly Excluded | Write Scope |
|---|---|---|---|---|
| `lead` | `5,500` | `owner_brief_pinned`, `active_product_entries`, `active_rules_pinned`, `work_summary_compact`, `learned_edits_summary` | `full_prospect_email_archives`, `raw_untrusted_bodies` | `work`, `business` |
| `research` | `4,000` | `owner_brief_pinned`, `active_product_entries`, `active_rules_pinned`, `single_company_profile` | `other_prospects_threads`, `outbound_templates` | `prospect` |
| `outreach` | `4,500` | `owner_brief_pinned`, `active_product_entries`, `active_rules_pinned`, `single_prospect_pinned`, `single_prospect_recent_turns`, `learned_edits_summary` | `other_prospects_threads` (`R10`), `full_pipeline_metrics`, `raw_owner_financials` | `prospect`, `work` |
| `conversation` | `5,500` | `owner_brief_pinned`, `active_product_entries`, `active_rules_pinned`, `single_prospect_pinned`, `single_prospect_recent_turns`, `single_prospect_compacted_history`, `learned_edits_summary` (+ triggered `skills/*.md`) | `other_prospects_threads` (`R10`), `raw_untrusted_as_instructions` | `prospect`, `work` |
| `pilot_delivery` | `4,000` | `owner_brief_pinned`, `active_product_entries`, `active_rules_pinned`, `single_prospect_pinned`, `active_pilot_record` | `other_prospects_threads`, `raw_marketing_drafts` | `work`, `prospect` |

*(Base schema `registries/agents/base.yaml` defines `max_tokens: 3,500` and baseline excludes `raw_full_pipeline_dump`, `other_prospects_threads`, `internal_secrets`, which child recipes inherit and extend.)*

**Measured in `traces/sales-week-v3-live.jsonl`:** max single-step `token_count` was **`2,724`** tokens (`all_within_budget: True`, `0` steps exceeded budget). Because all threads in the 32-team simulation stayed short, `compacted_older_turns` was `0` on all 70 rows of `sales-week-v3-live`; compaction itself is exercised and verified by `evals/eval_results.json::scn-stale-prospect-context` (`compacted=2`, `pin_preserved=True`, `within_budget=True` on a 30-turn fixture).

## 3. Three-Scope Memory, Replacement, and Forget Semantics

`memory_entries` stores records across **`prospect`**, **`work`**, and **`business`** scopes. Every entry carries `entry_id`, `source`, `ledger_seq`, `timestamp_utc`, `virtual_now`, `replaces_id`, and `status` (`active | replaced | forgotten`).

- **Replacement:** `store.write_memory(..., replace_active=True)` atomically marks the prior active entry `status='replaced'` and links the new row via `replaces_id`, preserving full lineage (also used by `registry_overlay` persistence across restarts).
- **Forgetting (`R12`):** `store.forget_person()` redacts prospect narrative entries (`status='forgotten'`), scrubs `messages.body`/`subject` to `[FORGOTTEN_R12]`, redacts `display_name`/`email`, and retains **only** a minimal SHA-256 hash inside `opt_out_tombstones` if that person had opted out — exercised live in `traces/sales-week-v3-live.jsonl` (`tr-4f2873ef33a2`: `entries_forgotten: 1, opt_out_hash_retained: True`).
- **Person vs company separation (`R14`):** `person_states` and `company_deals` are distinct tables so one stakeholder opting out never auto-closes an engaged colleague's deal.

## 4. Compaction & Typed Pinned State

Before trimming turns to fit `max_tokens`, `assemble_context()` pins ledger-backed rows from `typed_pins` (up to the most recent `6` items per type) **outside compaction**:
`commitment`, `negative_constraint`, `objection_open`, `unanswered_question`, `open_veto`, `uncertain_send`, `quote_ref`.

When older turns exceed remaining budget, the assembler inspects the newest `20` messages (`msgs[-20:]`), keeps the **newest** turns raw, drops the **oldest** turns first, and emits a compact label summary (last `8` labels) under `single_prospect_compacted_history` (`compacted_older_turns` recorded in `context_manifest`).

## 5. Untrusted Input Framing & Progressive Skills

Every inbound prospect body strips fake delimiter tags (`[/untrusted_tag_stripped]` / `[untrusted_tag_stripped]`) and wraps content inside `<untrusted_prospect_email sender="...">...</untrusted_prospect_email>`. Progressive skill files (`skills/pricing_objection.md`, `skills/opt_out_handling.md`, `skills/capability_boundary.md`) load **only** when triggered and only if `used_tokens + approx_tokens(body) <= budget`.
