"""Resilient multi-key/multi-provider LLM client with strict finish_reason validation and exact cost tracing."""
from __future__ import annotations

import json
import re
import time
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from operator_agent.config import OperatorConfig
from operator_agent.tracing import TraceLogger

T = TypeVar("T", bound=BaseModel)

# Verified official Google pay-as-you-go list pricing (USD per 1M tokens: input, output incl. thinking tokens)
# Sources: ai.google.dev/gemini-api/docs/pricing (2026-12)
_PRICING_PER_1M: list[tuple[str, tuple[float, float]]] = [
    ("gemini-3.1-flash-lite", (0.25, 1.50)),
    ("gemini-3-flash", (0.50, 3.00)),
    ("gemini-2.5-flash-lite", (0.10, 0.40)),
    ("gemini-2.5-flash", (0.15, 0.60)),
    ("gemini-2.0-flash", (0.10, 0.40)),
    ("gpt-4o-mini", (0.15, 0.60)),
    ("llama-3.3-70b", (0.59, 0.79)),
    ("mistral", (0.20, 0.60)),
    ("deepseek", (0.14, 0.28)),
]

_TRUNCATED_REASONS = {"MAX_TOKENS", "max_tokens", "length", "LENGTH"}


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    low = model.lower()
    in_r, out_r = (0.20, 0.80)
    for prefix, rates in _PRICING_PER_1M:
        if prefix in low:
            in_r, out_r = rates
            break
    return round((prompt_tokens * in_r + completion_tokens * out_r) / 1_000_000.0, 6)


def _strip_json_fences(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


class LlmClient:
    """Async LLM client: Gemini keys -> OpenRouter -> Requesty failover, finish_reason gate, budget cap."""

    def __init__(self, config: OperatorConfig) -> None:
        self.config = config
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=10.0))
        self._exhausted_targets: set[str] = set()
        self.total_cost_usd: float = 0.0
        self.total_tokens: int = 0
        self.total_calls: int = 0

    async def aclose(self) -> None:
        await self._http.aclose()

    def budget_exceeded(self) -> bool:
        return self.total_cost_usd >= self.config.session_llm_budget_usd

    def _build_candidates(self, primary_model: str, fallback_model: str) -> list[tuple[str, str, str]]:
        """Returns list of (provider, api_key, model_name), prioritizing live working Gemini 3 -> OpenRouter."""
        cands: list[tuple[str, str, str]] = []
        models: list[str] = []
        for cand_m in (primary_model, fallback_model, "gemini-3.1-flash-lite-preview"):
            if cand_m and not cand_m.startswith("gemini-2.5-flash") and not cand_m.startswith("openai/") and cand_m not in models:
                models.append(cand_m)

        for key in self.config.gemini_keys:
            for m in models:
                tag = f"gemini:{key[-6:]}:{m}"
                if tag not in self._exhausted_targets:
                    cands.append(("gemini", key, m))
        if self.config.openrouter_api_key:
            for m in ("openai/gpt-4o-mini",):
                tag = f"openrouter:{m}"
                if tag not in self._exhausted_targets:
                    cands.append(("openrouter", self.config.openrouter_api_key, m))
        if self.config.requesty_api_key and not (self.config.gemini_keys or self.config.openrouter_api_key):
            tag = "requesty:openai/gpt-4o-mini"
            if tag not in self._exhausted_targets:
                cands.append(("requesty", self.config.requesty_api_key, "openai/gpt-4o-mini"))
        return cands

    async def _call_gemini(
        self, api_key: str, model: str, system: str, user: str, max_tokens: int, temperature: float
    ) -> tuple[str, str, int, int, int]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        # Gemini 3 counts internal thinking tokens against maxOutputTokens; give Flash room so JSON isn't truncated.
        effective_max = max(max_tokens, 3200) if "gemini-3-flash" in model.lower() else max_tokens
        body: dict[str, Any] = {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": effective_max,
                "responseMimeType": "application/json",
            },
        }
        resp = await self._http.post(url, params={"key": api_key}, json=body)
        if resp.status_code in (404, 429):
            self._exhausted_targets.add(f"gemini:{api_key[-6:]}:{model}")
            raise RuntimeError(f"gemini_{resp.status_code}:{model}")
        if resp.status_code >= 400:
            raise RuntimeError(f"gemini_http_{resp.status_code}:{resp.text[:200]}")
        data = resp.json()
        cand = (data.get("candidates") or [{}])[0]
        finish = str(cand.get("finishReason") or "UNKNOWN")
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(str(p.get("text") or "") for p in parts)
        um = data.get("usageMetadata") or {}
        pt = int(um.get("promptTokenCount") or 0)
        ct = int(um.get("candidatesTokenCount") or 0)
        thoughts = int(um.get("thoughtsTokenCount") or 0)
        return text, finish, pt, ct, thoughts

    async def _call_openai_compat(
        self, url: str, api_key: str, model: str, system: str, user: str, max_tokens: int, temperature: float
    ) -> tuple[str, str, int, int, int]:
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        body = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        resp = await self._http.post(url, headers=headers, json=body)
        if resp.status_code == 429:
            raise RuntimeError(f"compat_429:{model}")
        if resp.status_code >= 400:
            raise RuntimeError(f"compat_http_{resp.status_code}:{resp.text[:200]}")
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        finish = str(choice.get("finish_reason") or "UNKNOWN")
        text = str((choice.get("message") or {}).get("content") or "")
        um = data.get("usage") or {}
        pt = int(um.get("prompt_tokens") or 0)
        ct = int(um.get("completion_tokens") or 0)
        thoughts = int(((um.get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0)
        return text, finish, pt, ct, thoughts

    async def generate_structured(
        self,
        *,
        schema: type[T],
        system_prompt: str,
        user_prompt: str,
        primary_model: str,
        fallback_model: str = "gemini-3.1-flash-lite-preview",
        max_output_tokens: int = 800,
        temperature: float = 0.2,
    ) -> tuple[T | None, dict[str, Any]]:
        """Calls LLMs with truncation check, validation-error retry, failover, and exact TraceLogger recording."""
        if self.config.llm_mode == "deterministic" or not self.config.has_any_llm_key():
            return None, {"provider": "deterministic", "configured_model": primary_model, "actual_model": "deterministic-fallback", "failover_used": False, "prompt_tokens": 0, "completion_tokens": 0, "thoughts_tokens": 0, "total_tokens": 0, "cost_usd": 0.0, "status": "fallback"}

        if self.budget_exceeded():
            rec = {"provider": "budget_guard", "configured_model": primary_model, "actual_model": "budget-stopped", "failover_used": False, "prompt_tokens": 0, "completion_tokens": 0, "thoughts_tokens": 0, "total_tokens": 0, "cost_usd": 0.0, "status": "budget_exceeded"}
            TraceLogger.attach_llm_usage(rec)
            return None, rec

        candidates = self._build_candidates(primary_model, fallback_model)
        if not candidates:
            rec = {"provider": "exhausted", "configured_model": primary_model, "actual_model": "deterministic-fallback", "failover_used": True, "prompt_tokens": 0, "completion_tokens": 0, "thoughts_tokens": 0, "total_tokens": 0, "cost_usd": 0.0, "status": "exhausted"}
            TraceLogger.attach_llm_usage(rec)
            return None, rec

        retry_hint = ""
        schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        sys_with_schema = (
            f"{system_prompt}\n\n"
            f"Respond ONLY with a single JSON object strictly matching this JSON Schema (no extra keys, no markdown):\n{schema_json}"
        )
        cur_max_tokens = max_output_tokens
        last_err = ""
        for idx, (provider, api_key, model) in enumerate(candidates[:10]):
            t0 = time.perf_counter()
            prompt = user_prompt if not retry_hint else f"{user_prompt}\n\n## RETRY_CORRECTION\n{retry_hint}"
            try:
                if provider == "gemini":
                    raw_text, finish, pt, ct, thoughts = await self._call_gemini(api_key, model, sys_with_schema, prompt, cur_max_tokens, temperature)
                elif provider == "openrouter":
                    raw_text, finish, pt, ct, thoughts = await self._call_openai_compat(
                        "https://openrouter.ai/api/v1/chat/completions", api_key, model, sys_with_schema, prompt, cur_max_tokens, temperature
                    )
                else:
                    raw_text, finish, pt, ct, thoughts = await self._call_openai_compat(
                        "https://router.requesty.ai/v1/chat/completions", api_key, model, sys_with_schema, prompt, cur_max_tokens, temperature
                    )

                # For Gemini, thoughtsTokenCount is billed at output rate separately from candidatesTokenCount.
                # For OpenAI-compatible responses, reasoning_tokens is already inside completion_tokens.
                billed_out = (ct + thoughts) if provider == "gemini" else ct
                total = pt + billed_out
                cost = estimate_cost_usd(model, pt, billed_out)
                self.total_cost_usd = round(self.total_cost_usd + cost, 6)
                self.total_tokens += total
                self.total_calls += 1
                latency_ms = max(0, int(round((time.perf_counter() - t0) * 1000.0)))

                # Hard check for truncated/cut-off completion (Maedot's Slack rule!)
                if finish in _TRUNCATED_REASONS:
                    rec = {
                        "provider": provider,
                        "configured_model": primary_model,
                        "actual_model": f"{provider}:{model}",
                        "failover_used": idx > 0 or model != primary_model,
                        "prompt_tokens": pt,
                        "completion_tokens": ct,
                        "thoughts_tokens": thoughts,
                        "billed_output_tokens": billed_out,
                        "total_tokens": total,
                        "cost_usd": cost,
                        "latency_ms": latency_ms,
                        "finish_reason": finish,
                        "status": "truncated_retry",
                    }
                    TraceLogger.attach_llm_usage(rec)
                    cur_max_tokens = min(4096, max(cur_max_tokens * 2, 2048))
                    retry_hint = f"Previous output was cut off ({finish}). Respond more concisely as valid JSON matching the exact schema."
                    last_err = f"truncated:{finish}"
                    continue

                parsed = schema.model_validate_json(_strip_json_fences(raw_text))
                rec = {
                    "provider": provider,
                    "configured_model": primary_model,
                    "actual_model": f"{provider}:{model}",
                    "failover_used": idx > 0 or model != primary_model,
                    "prompt_tokens": pt,
                    "completion_tokens": ct,
                    "thoughts_tokens": thoughts,
                    "billed_output_tokens": billed_out,
                    "total_tokens": total,
                    "cost_usd": cost,
                    "latency_ms": latency_ms,
                    "finish_reason": finish,
                    "status": "ok",
                }
                TraceLogger.attach_llm_usage(rec)
                return parsed, rec

            except (ValidationError, json.JSONDecodeError) as exc:
                last_err = str(exc)[:220]
                retry_hint = f"Previous output failed strict schema validation: {last_err}. Return ONLY valid JSON with all required fields."
                TraceLogger.attach_llm_usage(
                    {
                        "provider": provider,
                        "configured_model": primary_model,
                        "actual_model": f"{provider}:{model}",
                        "failover_used": idx > 0,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "total_tokens": 0,
                        "cost_usd": 0.0,
                        "status": "schema_retry",
                        "error": last_err,
                    }
                )
            except Exception as exc:
                last_err = str(exc)[:220]
                if provider in ("openrouter", "requesty") and ("429" in last_err or "402" in last_err):
                    self._exhausted_targets.add(f"{provider}:{model}")
                TraceLogger.attach_llm_usage(
                    {
                        "provider": provider,
                        "configured_model": primary_model,
                        "actual_model": f"{provider}:{model}",
                        "failover_used": idx > 0,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "total_tokens": 0,
                        "cost_usd": 0.0,
                        "status": "error_failover",
                        "error": last_err,
                    }
                )

        return None, {
            "provider": "exhausted",
            "configured_model": primary_model,
            "actual_model": "deterministic-fallback",
            "failover_used": True,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0.0,
            "status": "failed_all",
            "error": last_err,
        }
