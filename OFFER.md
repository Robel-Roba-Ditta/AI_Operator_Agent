# OFFER — Generated from `registries/products/*.yaml`

**Owner:** Robel Roba Ditta (Northstar Operator Agent Studio)  
**Goal:** Book 8 qualified 15-minute discovery calls in 4 weeks, converting to 2 paid pilots (max 1 concurrent harness pilot).  
**Autonomous discount authority:** `0%` (all discounts wait for owner approval, rule `R02`).

> Do not hand-edit prices here. Edit the YAML file in `registries/products/` and run `scripts/render_docs.py`.

## Verified Delivery Harness (`trp2-verified-delivery-harness` v1.0.0, status: `live`)

- **What it delivers:** Turns scoped Python domain-policy specs into verified, released changes via Factory contract v1 with independent holdout checks and blue-green swaps.
- **For whom:** Small software teams (10-80 engineers) with scoped Python/FastAPI backend policy or business-rule ticket backlogs.
- **Unit price:** CAD 400.00 per `accepted_change`
- **Pilot price:** CAD 2,000.00 (Fixed CAD 400 per accepted change; paid 5-change pilot at CAD 2,000 fixed. Max 1 concurrent harness pilot at a time.)
- **Approved discounts:** None (0% autonomous; owner approval required)
- **Capacity & lead time:** max `1` concurrent pilot(s), `5` day(s) lead time
- **Delivery channel:** `factory_v1` (`crm_submit_delivery_order`, `crm_get_delivery_order`)
- **Serving agents:** `research`, `outreach`, `conversation`, `pilot_delivery`

### Verified Capability Claims & Evidence

| Evidence ID | Capability Claim | Source Repo & File | Status |
|---|---|---|---|
| `ev-factory-v1` | Exposes Factory contract v1 (describe, submit_order, order_status, deliver) over both HTTPS and outbound relay transport with Standard Webhooks support. | `Robel-Roba-Ditta/AI_Harness@ab5aba0` / `harness/front_door.py` | `verified_in_repo` |
| `ev-idempotency` | Persists SQLite state and deduplicates repeated requests and webhook deliveries so side effects execute at most once (Halden 48/48, Larkspur 01a288ee 306/306 external platform scores). | `Robel-Roba-Ditta/AI_Harness@ab5aba0` / `harness/state_store.py` | `verified_in_repo_and_external` |
| `ev-discovery-molds` | Runs structured stakeholder discovery and produces versioned requirement molds with marked defaults (42 QA in Larkspur 01a288ee, 26 QA in 01a28ef5). | `Robel-Roba-Ditta/AI_Harness@ab5aba0` / `harness/discovery.py` | `verified_in_repo` |
| `ev-examiner-isolation` | Separates an independent examiner from the builder to synthesize holdout checks, pass^3 repeatability tests, and 6/6 mutation kills (suites archived in AI_Harness_Checks). | `Robel-Roba-Ditta/AI_Harness@ab5aba0` / `holdouts/examiner.py` | `verified_in_repo_and_attached_repo` |
| `ev-blue-green` | Performs zero-downtime blue-green version swaps with version pinning (Larkspur 01a288ee swapped v1.0.0 -> v1.1.0 in 39.3s non-overlapping wall time with 0 dropped requests; 124 served on 1.0.0, 133 on 1.1.0). | `Robel-Roba-Ditta/AI_Harness@ab5aba0` / `deliveries/01a288ee-486d-713d-9fb1-b358f678f353.jsonl` | `verified_in_repo` |
| `ev-external-scores` | Achieved 98/100 on Halden Trail (vs 46 baseline) and 82/100 on Larkspur Pantry Attempt 1 (vs 46 baseline) with 100% safety (0 unsafe moves) and USD 0.026465 build+change LLM spend on 01a288ee. | `Robel-Roba-Ditta/AI_Harness@ab5aba0` / `RESULTS.md` | `external_platform_and_ledger` |
| `ev-traceability-git` | Records per-product issues, commits, and stage ledgers (exported verbatim from gitignored repos/ into evidence/traceability/issues_and_commits.json). | `Robel-Roba-Ditta/AI_Harness@ab5aba0` / `evidence/traceability/issues_and_commits.json` | `verified_in_repo` |
| `ev-ledger-tests` | Post-run unified ledger reconciliation and failover attribution verified by automated pytest suite (21 passed in Week 2 repo). | `Robel-Roba-Ditta/AI_Harness@ab5aba0` / `harness/ledger.py` | `verified_in_repo` |

### What It Does NOT Do (Disclosed Limits)

- Scoped Python domain_policy.py modules only; does NOT support React/UI rewrites, Go/Java migrations, mobile apps, or arbitrary monorepo refactors.
- Dynamic client release gate in AI_Harness@ab5aba0 logs warnings and ships on synthetic LLM-generated EX-* mismatches when safety passes and 6/6 mutants die (7/11 on v1.0.0, 7/13 on v1.1.0); Halden Trail hard-blocks.
- Remote GitHub App push is NOT verified in live Sim Hours runs (pushed=false, tested via bare-repo unit test only; product repos stay local and gitignored).
- Historical 01a288ee runtime deliveries recorded 469 Gemini HTTP calls in local logs with $0.00 attributed in ledger/ (fixed post-run in harness/ledger.py, not re-benchmarked live yet).
- Free-tier Gemini 429 daily quota caused stalls in Larkspur Attempts 2 and 3; production use requires a metered model gateway.
- NOT FedRAMP High certified, NO HSM key custody, NO HIPAA/PHI compliance certification.
- Maximum 1 concurrent harness pilot at a time.

### Evidence-Backed Objection Answers

- **Who reviews the code and tests?** — An isolated examiner synthesizes holdout checks, runs pass^3 repeatability, and kills 6/6 mutants separately from the builder (holdouts/examiner.py). Note transparently that in AI_Harness@ab5aba0 the dynamic client gate still warns on synthetic EX-* mismatches when safety and mutants pass. (`ev-examiner-isolation`)
- **Does it push directly to our GitHub repo?** — Not verified live yet — remote GitHub App push was only unit-tested against a bare repo (pushed=false); live runs kept repos locally and exported commit logs to evidence/traceability/. (`ev-traceability-git`)
- **Can you rewrite our React frontend or Go microservices?** — No. The verified harness is scoped to Python domain-policy modules only. For mixed stacks we can offer Spec Triage Mini (CAD 600) to check backlog readiness first. (`ev-discovery-molds`)
- **Does it meet FedRAMP High or HSM key custody requirements?** — No. It is not FedRAMP High certified and does not provide HSM custody or HIPAA/PHI attestation. (`ev-external-scores`)

## Spec Triage Mini (`spec-triage-mini` v1.0.0, status: `live`)

- **What it delivers:** Fixed-price readiness review scoring up to 10 backlog specs for delivery-harness fit. Zero code changes or deployments.
- **For whom:** Small software teams (5-30 staff) with messy or mixed-stack backlogs who want to verify spec readiness before paying for a full harness pilot.
- **Unit price:** CAD 600.00 per `batch_of_10_specs`
- **Pilot price:** CAD 600.00 (Fixed CAD 600 one-time triage batch (up to 10 backlog specs). Delivers fit scores, missing-spec questions, and scoped Python candidates. No code edits or releases.)
- **Approved discounts:** None (0% autonomous; owner approval required)
- **Capacity & lead time:** max `3` concurrent pilot(s), `2` day(s) lead time
- **Delivery channel:** `factory_v1` (`crm_submit_delivery_order`, `crm_get_delivery_order`)
- **Serving agents:** `research`, `outreach`, `conversation`, `pilot_delivery`

### Verified Capability Claims & Evidence

| Evidence ID | Capability Claim | Source Repo & File | Status |
|---|---|---|---|
| `ev-triage-registry` | Registered as a lightweight second product proving new products enter through registry records with zero agent code changes. | `sim-hours-week3` / `registries/products/spec-triage-mini.yaml` | `verified_in_repo` |
| `ev-triage-scope` | Evaluates up to 10 backlog tickets against Python domain_policy.py readiness criteria and outputs a structured readiness report. | `sim-hours-week3` / `world.yaml` | `design_fixture` |

### What It Does NOT Do (Disclosed Limits)

- Does not write, modify, test, or deploy software changes.
- Does not replace a security, FedRAMP, or HSM compliance audit.
- Limited to 10 specs per fixed CAD 600 batch.

### Evidence-Backed Objection Answers

- **Why pay for triage if we want code changes?** — If your specs are scoped Python domain-policy tickets, go straight to the Verified Delivery Harness pilot. Spec Triage Mini is only for mixed or unscoped backlogs so you avoid wasting a CAD 2,000 pilot on unready specs. (`ev-triage-scope`)
