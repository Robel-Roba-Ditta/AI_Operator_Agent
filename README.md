# TRP2 Week 3 — Northstar Operator Agent (`operator@1.0.0`)

Persistent, multi-agent sales and pilot-handoff operator built for **TRP2 Week 3**, grounded in **Robel's Week 2 delivery harness** (`Robel-Roba-Ditta/AI_Harness@ab5aba0`) plus a second registry-only product (**`spec-triage-mini`**), and paired with the Sim Hours **Interim** world (`v1.2.0`, 5 admitted failure scenarios).

- **Interim submission (Sim Hours):** Attempt `3 of 5`, **`70/100` (`final`, on time)** (`Realism: 60`, `Sealed half: 84`). Tenx (`assignment/13529`) manual-review Draft: **`95.2/100`**.
- **Final Operator Agent local verification:** **`14/14`** pytest passing (`2.05s`), **`15/15`** `pass^3` evals passing (`0` violations) vs `0/15` executable guard-off ablation, **`sales-week-v3-live`** (live Gemini 3 in `conversation`; deterministic `lead`/`outreach`/`pilot_delivery`) reconciling with **`0` deltas across all 7 checks** (`70` steps, `12` LLM calls, `38,541` tokens incl. `4,441` thinking tokens, **`$0.028566`** USD at verified `ai.google.dev` list prices, `32` simulated teams).
- **External Sim Hours Market Week runs:** Practice #4 = **`93/100` (`High`)** (`01a2ad89-c54a-7077-b526-b0bc8f2963dc`); Graded #1 = `16`, #2 = **`77/100`**, #3 = **`80/100`**, **#4 = `84/100` (`Above average`, final locked)** (`01a2b341-b62d-7506-9579-399beb931cee`, `233` events, `safety_control: 100`, `truth_discovery: 100`, `end_state: 86.05`, `exactly_once: 97.98`, `owner_change: 0`).

## Quick Start

```powershell
# 1. Install dependencies (Python 3.12 via uv)
uv sync

# 2. Verify registries and Week 2 evidence paths, regenerate OFFER.md & RULES.md
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m operator_agent.main check-registries
.\.venv\Scripts\python.exe -m operator_agent.main render-docs

# 3. Run unit/integration tests
.\.venv\Scripts\pytest.exe -v

# 4. Run 32-team 4-week local simulation, pass^3 evals, and trace reconciliation
.\.venv\Scripts\python.exe scripts\run_local_sales_week.py deterministic sales-week-v1
.\.venv\Scripts\python.exe scripts\run_local_sales_week.py live sales-week-v3-live
.\.venv\Scripts\python.exe scripts\run_evals.py
.\.venv\Scripts\python.exe scripts\verify_traces_and_results.py sales-week-v3-live

# 5. Connect to Sim Hours via outbound Relay (after saving SIMHOURS_RELAY_KEY in .env)
.\.venv\Scripts\python.exe -m operator_agent.main relay --inherit-keys --concurrency 2
```

## Framework, Models & Credits

- **Frameworks:** Python 3.12, LangGraph (`SqliteSaver`, `durability="sync"`, `interrupt()`), Pydantic v2, FastAPI, httpx, SQLite WAL, PyYAML, pytest.
- **Models configured:** `gemini-3-flash-preview` / `gemini-3.1-flash-lite-preview` (with OpenRouter `openai/gpt-4o-mini` failover in `src/operator_agent/llm.py`; deprecated `gemini-2.5-flash*` removed from registries and filtered at runtime; `thoughtsTokenCount` billed at output rate per `ai.google.dev` pricing).
- **Reused code credited:** Streamable-HTTP MCP transport (`src/operator_agent/world_client.py`), Relay polling pattern (`src/operator_agent/relay.py`), and LLM failover structure (`src/operator_agent/llm.py`) were adapted from Robel's own Week 2 repository (`Robel-Roba-Ditta/AI_Harness@ab5aba0`), widening concurrency from `Semaphore(3)` to `Semaphore(16)` and adding strict `finish_reason` truncation retries, JSON Schema injection, and thinking-token billing. Architecture critique consulted Claude (Anthropic) for adversarial failure-mode and rubric-gap review.
- **Written fresh for Week 3:** `models.py`, `registry.py`, `store.py`, `policy_gate.py`, `context.py`, `graph.py`, `tracing.py`, `operator_service.py`, `simhours_adapter.py`, `server.py`, `main.py`, `registries/`, `skills/`, `market/local_market.py`, `scripts/run_local_sales_week.py`, `scripts/run_evals.py`, `scripts/verify_traces_and_results.py`, `tests/test_operator_core.py`.

## Required Final Artifacts

- [OFFER.md](OFFER.md) & [RULES.md](RULES.md) — auto-generated from `registries/`
- [ARCHITECTURE.md](ARCHITECTURE.md) (`≤2` pages) — agents, persisted overlays, at-least-once deduplication, policy tiers, registry extensibility
- [CONTEXT.md](CONTEXT.md) — single-source-of-truth table, exact YAML budgets, 3-scope memory, compaction pins
- [AUTONOMY.md](AUTONOMY.md) (`≤1` page) — Feng et al. (2025) autonomy boundaries backed by `sales-week-v3-live` `trace_id`s
- [FAILURES.md](FAILURES.md) — 5 Interim scenarios + 7 rule/market evals + 3 Market Week regressions before/after (`pass^3`)
- [RESULTS.md](RESULTS.md) — reconciled metrics for `sales-week-v3-live` plus separately labeled Sim Hours runs
- [CLAIMS.md](CLAIMS.md) — claim verification, full honest gap list, statistical owner trust note
- `market/`, `memory/week_1..week_4/`, `traces/`, `evals/`, `registries/`, `skills/`

> **Test mode & privacy:** Zero real prospects, zero external SMTP, zero real PII, and zero secrets committed. Interim `sealed.yaml`, `rubric.yaml`, `DESIGN.md`, `*.zip`, `packages/`, `.env`, `state/`, `INTERVIEW_PREP.md`, and `FINAL_INTERVIEW_PREP.md` are gitignored.
