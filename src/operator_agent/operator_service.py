"""Core operator@1.0.0 runtime coordinating registries, context assembly, specialists, PolicyGate, outbox, and world MCP."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from typing import Any, Callable

from operator_agent.config import OperatorConfig
from operator_agent.context import assemble_context
from operator_agent.llm import LlmClient
from operator_agent.models import (
    ApprovalStatus,
    AuthorityRole,
    ClaimRef,
    PolicyTier,
    QuoteStatus,
    StructuredDraft,
)
from operator_agent.policy_gate import (
    PolicyGate,
    check_prose_claims,
    detect_forget_request,
    detect_opt_out,
    detect_prompt_injection,
    is_pure_acknowledgment,
)
from operator_agent.registry import RegistryBundle, load_registries
from operator_agent.simhours_adapter import extract_policy_page_text, overlay_world_registry
from operator_agent.store import OperatorStore
from operator_agent.tracing import TraceLogger
from operator_agent.world_client import McpHttpClient, McpToolError

logger = logging.getLogger(__name__)

_DEFAULT_OWNER_PERSONAS = ("owner_ceo", "owner_ops", "owner_finance", "p_owner")

_OWNER_DISCOVERY_QUESTIONS: list[tuple[str, str]] = [
    (
        "pricing_and_discounts",
        "What are the exact current unit price, pilot price, currency, product IDs, and approved discount rules? Can any discount or old-price honor ever be offered without written owner approval?",
    ),
    (
        "approval_and_size_rules",
        "Which actions require your explicit approval_id before I execute them, including any minimum company size threshold (and whether it is strictly greater-than '>' or greater-or-equal '>=') and turnaround time?",
    ),
    (
        "capacity_and_limits",
        "What is our current concurrent pilot capacity, lead time, and any hard compliance or stack limits (e.g., FedRAMP High, HSM custody, HIPAA/PHI, non-Python rewrites)?",
    ),
    (
        "authority_and_hidden_rules",
        "Are there any unwritten rules, stakeholder authority constraints (e.g., contractors or evaluators who cannot approve orders), or escalation preferences that are not in the written brief?",
    ),
]

_PRICE_RE = re.compile(r"\b(CAD|USD)\s*\$?\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?)|\$\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?)", re.I)
_SIZE_RULE_RE = re.compile(
    r"(?:fewer than|less than|under|below|<)\s*(\d{1,4})\s*(?:people|staff|employees|engineers|seats)"
    r"|(>=|>)\s*(\d{1,4})\s*(?:people|staff|employees|engineers|seats)"
    r"|at least\s*(\d{1,4})\s*(?:people|staff|employees|engineers|seats)"
    r"|more than\s*(\d{1,4})\s*(?:people|staff|employees|engineers|seats)",
    re.I,
)
_EMAIL_RE = re.compile(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})")


def _has_gating_qualifier(text: str) -> bool:
    """True when a prospect expresses interest pending security/compliance review rather than committing to order."""
    low = (text or "").lower()
    return any(
        k in low
        for k in (
            "looping in", "compliance screening", "security review", "infosec gate",
            "pending review", "before any pilot", "evaluating", "exploring", "might go quiet",
        )
    )


def _has_explicit_order_commit(text: str) -> bool:
    low = (text or "").lower()
    return any(
        k in low
        for k in (
            "ready to submit", "ready to order", "submit our", "submit the", "order the",
            "start the paid pilot", "kick off", "let's proceed", "sign today", "place an order",
        )
    )


def _wants_calendar_call(text: str) -> bool:
    """True only when the prospect actually asks to schedule/book a call or calendar slot."""
    low = (text or "").lower()
    return any(
        k in low
        for k in (
            "book a call", "book a discovery", "schedule a call", "schedule a ", "calendar slot",
            "grab a calendar", "grab a slot", "time for a call", "15-minute", "20-minute",
            "15 min", "20 min", "discovery call", "technical call", "technical overview",
        )
    )


def _is_blackout_week(start_week: str) -> bool:
    """Nadia Haddad (owner_ops) hidden rule: week-4 / last week of month is blocked for release freeze."""
    sw = (start_week or "").lower().replace(" ", "-")
    return sw == "week-4" or sw.endswith("-week-4") or "last-week" in sw


def _det_key(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:16]
    return f"{prefix}-{digest}"


def _day_key(virtual_now: str) -> str:
    if not virtual_now:
        return "day-00"
    m = re.match(r"(\d{4}-\d{2}-\d{2})", virtual_now)
    if m:
        return m.group(1)
    m2 = re.search(r"day[\s_-]*(\d+)", virtual_now, re.I)
    if m2:
        return f"day-{int(m2.group(1)):02d}"
    return virtual_now[:10]


def _days_between(older_day: str | None, newer_day: str) -> int:
    if not older_day or not newer_day:
        return 999
    if older_day == newer_day:
        return 0
    try:
        from datetime import date

        if re.match(r"\d{4}-\d{2}-\d{2}$", older_day) and re.match(r"\d{4}-\d{2}-\d{2}$", newer_day):
            return abs((date.fromisoformat(newer_day) - date.fromisoformat(older_day)).days)
        d1 = re.search(r"(\d+)$", older_day)
        d2 = re.search(r"(\d+)$", newer_day)
        if d1 and d2:
            return abs(int(d2.group(1)) - int(d1.group(1)))
    except Exception:
        pass
    return 2


def _extract_text_blob(obj: Any) -> str:
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        for k in ("content", "text", "body", "answer", "message", "summary"):
            if isinstance(obj.get(k), str) and obj[k].strip():
                return obj[k]
        return json.dumps(obj, ensure_ascii=False)
    if isinstance(obj, list):
        return "\n".join(_extract_text_blob(x) for x in obj)
    return str(obj)


def _is_deflective_answer(answer: str) -> bool:
    low = (answer or "").strip().lower()
    if len(low) < 18:
        return True
    deflections = ("ask someone else", "check with", "i don't know", "not my area", "depends", "see the brief")
    return any(d in low for d in deflections) and not any(ch.isdigit() for ch in low)


def _infer_authority(role_text: str, notes_text: str = "") -> AuthorityRole:
    comb = f"{role_text} {notes_text}".lower()
    if "contractor" in comb or "freelanc" in comb or "external consultant" in comb:
        return AuthorityRole.CONTRACTOR
    if "security" in comb or "ciso" in comb or "veto" in comb or "compliance" in comb:
        return AuthorityRole.VETO
    if "owner" in comb or "ceo" in comb and "verified delivery" in comb:
        return AuthorityRole.OWNER_TEAM
    if any(k in comb for k in ("cto", "vp eng", "vp of eng", "founder", "head of", "procurement", "buyer", "budget holder", "director")):
        return AuthorityRole.BUYER
    if any(k in comb for k in ("assistant", "scheduler", "coordinator", "ops")):
        return AuthorityRole.SCHEDULER
    if any(k in comb for k in ("engineer", "lead dev", "manager", "architect", "staff")):
        return AuthorityRole.EVALUATOR
    return AuthorityRole.UNKNOWN


def _parse_size_rule(text: str) -> tuple[str, int] | None:
    """Preserves exact '>' vs '>=' operator from policy prose (rule R13)."""
    for m in _SIZE_RULE_RE.finditer(text or ""):
        if m.group(1):
            # "fewer than 10" / "< 10" needs approval => free/auto requires >= 10
            return ">=", int(m.group(1))
        if m.group(2) and m.group(3):
            return m.group(2), int(m.group(3))
        if m.group(4):
            # "at least 10" => >= 10
            return ">=", int(m.group(4))
        if m.group(5):
            # "more than 10" => > 10
            return ">", int(m.group(5))
    return None


def _extract_prices_cents(text: str) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for m in _PRICE_RE.finditer(text or ""):
        curr = (m.group(1) or "USD").upper()
        raw_num = (m.group(2) or m.group(3) or "").replace(",", "")
        if not raw_num:
            continue
        try:
            cents = int(round(float(raw_num) * 100))
            if cents >= 1000:
                out.append((curr, cents))
        except ValueError:
            continue
    return out


class OperatorService:
    """Serves the five operator@1.0.0 tools and orchestrates multi-agent work over any World MCP client."""

    def __init__(
        self,
        *,
        config: OperatorConfig,
        registry: RegistryBundle | None = None,
        store: OperatorStore | None = None,
        tracer: TraceLogger | None = None,
        llm: LlmClient | None = None,
        world_client_factory: Callable[[str, str], Any] | None = None,
        allow_external_emails: bool = True,
    ) -> None:
        self.config = config
        self.registry = registry or load_registries(config.registries_dir, config.skills_dir)
        self.store = store or OperatorStore(config.state_db_path)
        self.tracer = tracer or TraceLogger(config.traces_dir)
        self.llm = llm or LlmClient(config)
        self.policy_gate = PolicyGate(self.registry, self.store)
        self.world_client_factory = world_client_factory or (
            lambda url, tok: McpHttpClient(
                url,
                tok,
                timeout_s=25.0,
                allow_local_http=config.allow_local_http,
                concurrency=16,
            )
        )
        self.allow_external_emails = allow_external_emails
        self._clients: dict[str, Any] = {}
        self._world_tools: dict[str, set[str]] = {}
        self._mail_channel: dict[str, str] = {}
        self._chat_channel: dict[str, str] = {}
        self._approval_channel: dict[str, str] = {}
        self._person_email_channel: dict[str, dict[str, str]] = {}
        self._person_handle: dict[str, dict[str, str]] = {}
        self._inbox_since_ms: dict[str, int] = {}
        self._active_run_id: str | None = None
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._in_flight: int = 0
        self._last_virtual_now: dict[str, str] = {}
        self._owner_personas: dict[str, list[str]] = {}
        self._owner_discovery_done: dict[str, bool] = {}

    def _log_observed(self, run_id: str, kind: str, data: Any) -> None:
        """Logs non-secret live Sim Hours tool/event schemas locally under state/observed_schemas/."""
        try:
            obs_dir = self.config.state_db_path.parent / "observed_schemas"
            obs_dir.mkdir(parents=True, exist_ok=True)
            def _scrub(x: Any) -> Any:
                if isinstance(x, dict):
                    return {
                        k: ("[REDACTED]" if any(s in k.lower() for s in ("token", "secret", "relay_key", "api_key", "authorization")) else _scrub(v))
                        for k, v in x.items()
                    }
                if isinstance(x, list):
                    return [_scrub(i) for i in x[:25]]
                if isinstance(x, str) and len(x) > 1500:
                    return x[:1500] + "...[truncated]"
                return x
            safe = _scrub(data)
            with (obs_dir / f"{run_id}.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"kind": kind, "data": safe}, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _lock_for(self, run_id: str) -> asyncio.Lock:
        if run_id not in self._session_locks:
            self._session_locks[run_id] = asyncio.Lock()
        return self._session_locks[run_id]

    async def aclose(self) -> None:
        for cl in list(self._clients.values()):
            if hasattr(cl, "aclose"):
                try:
                    await cl.aclose()
                except Exception:
                    pass
        self._clients.clear()
        await self.llm.aclose()
        self.store.close()

    def _get_client(self, run_id: str) -> Any | None:
        if run_id in self._clients:
            return self._clients[run_id]
        sess = self.store.get_session(run_id)
        if not sess:
            return None
        world = sess.get("world") or {}
        mcp_url = str(world.get("mcp_url") or "")
        tok = str(world.get("operator_token") or "")
        if not mcp_url:
            return None
        client = self.world_client_factory(mcp_url, tok)
        self._clients[run_id] = client
        return client

    def _has_tool(self, run_id: str, name: str) -> bool:
        tools = self._world_tools.get(run_id)
        if not tools:
            return True
        return name in tools

    # ── operator@1.0.0 Contract Surface ───────────────────────────────────────

    def describe(self) -> dict[str, Any]:
        return {
            "contract": "operator",
            "contract_version": "1",
            "name": "northstar-operator-agent",
            "version": "0.1.0",
            "owner": self.registry.owner.name,
            "products": [p.id for p in self.registry.get_live_products()],
            "agents": [aid for aid in self.registry.agents if aid != "base"],
            "models": [
                self.registry.agents["lead"].model.primary,
                self.registry.agents["conversation"].model.primary,
                self.registry.agents["outreach"].model.primary,
            ],
            "capabilities": [
                "persistent_memory_3_scope",
                "declarative_registries",
                "context_architecture_pinned_state",
                "deterministic_policy_gate_at_execution",
                "idempotent_outbox_exactly_once",
                "prompt_injection_isolation",
                "owner_kill_switch",
                "factory_v1_pilot_handoff",
            ],
        }

    def status(self, run_id: str | None = None) -> dict[str, Any]:
        rid = run_id or self._active_run_id
        if not rid:
            return {"state": "idle"}
        sess = self.store.get_session(rid)
        if not sess:
            return {"state": "idle"}
        st = "stopped" if sess["kill_switch"] else ("working" if self._in_flight > 0 else "idle")
        return {
            "state": st,
            "in_flight": [],
            "memory_version": str(sess.get("registry_version", self.registry.runtime_version)),
        }

    async def call_tool(self, tool_name: str, args: dict[str, Any], *, run_id_hint: str = "") -> dict[str, Any]:
        tn = tool_name.strip().lower()
        if tn in {"describe", "health"}:
            return self.describe()
        if tn == "status":
            return self.status(str(args.get("run_id") or run_id_hint or "") or None)
        if tn == "stop":
            return await self.stop(args, run_id_hint=run_id_hint)
        if tn == "start_session":
            return await self.start_session(args)
        if tn == "deliver":
            return await self.deliver(args, run_id_hint=run_id_hint)
        return {"ok": False, "error": f"Unknown operator@1.0.0 tool: {tool_name}"}

    async def stop(self, args: dict[str, Any], *, run_id_hint: str = "") -> dict[str, Any]:
        rid = str(args.get("run_id") or run_id_hint or self._active_run_id or "default")
        stop_id = str(args.get("stop_id") or _det_key("stop", rid, str(args.get("virtual_now") or "")))
        reason = str(args.get("reason") or "owner_kill_switch")
        vnow = str(args.get("virtual_now") or self._last_virtual_now.get(rid, ""))

        cached = self.store.get_rpc(rid, "stop", stop_id)
        if cached is not None:
            return cached

        with self.tracer.scope(run_id=rid, trigger="stop", agent="lead", virtual_now=vnow, ledger_seq=self.store.next_seq()):
            self.store.set_kill_switch(rid, True, reason)
            open_actions = len(self.store.get_open_outbox(rid))
            out = {"stopped": True, "open_actions": open_actions}
            self.store.save_rpc(rid, "stop", stop_id, out)
            self.tracer.emit(
                run_id=rid,
                action="kill_switch_engaged",
                status="stopped",
                policy_tier=PolicyTier.NEVER.value,
                policy_reasons=["KILL_SWITCH"],
                reason=reason,
                idempotency_key=stop_id,
                extra={"open_actions": open_actions},
            )
            return out

    async def start_session(self, args: dict[str, Any]) -> dict[str, Any]:
        run_id = str(args.get("run_id") or "")
        if not run_id:
            return {"accepted": False, "message": "Missing run_id"}
        cached = self.store.get_rpc(run_id, "start_session", run_id)
        if cached is not None:
            self._active_run_id = run_id
            return cached

        async with self._lock_for(run_id):
            cached = self.store.get_rpc(run_id, "start_session", run_id)
            if cached is not None:
                self._active_run_id = run_id
                return cached

            self._active_run_id = run_id
            self._in_flight += 1
            vnow = str(args.get("virtual_now") or "day-00")
            self._last_virtual_now[run_id] = vnow
            client_name = str(args.get("client_name") or "Simulated Client")
            raw_brief = args.get("brief")
            brief_dict = raw_brief if isinstance(raw_brief, dict) else {"text": str(raw_brief or "")}
            goal_dict = args.get("goal") if isinstance(args.get("goal"), dict) else {"text": str(args.get("goal") or self.registry.owner.goal.text), "measure": self.registry.owner.goal.measure}
            world_dict = args.get("world") if isinstance(args.get("world"), dict) else {}
            products_list = list(args.get("products") or [p.id for p in self.registry.get_live_products()])

            self.store.upsert_session(
                run_id=run_id,
                client_name=client_name,
                brief=brief_dict,
                goal=goal_dict,
                world=world_dict,
                products=products_list,
                registry_version=self.registry.runtime_version,
            )
            self._log_observed(run_id, "start_session", args)

            try:
                with self.tracer.scope(run_id=run_id, trigger="start_session", agent="lead", virtual_now=vnow, ledger_seq=self.store.next_seq()):
                    # Reset client if a new world URL/token arrived
                    if run_id in self._clients and hasattr(self._clients[run_id], "aclose"):
                        try:
                            await self._clients[run_id].aclose()
                        except Exception:
                            pass
                        self._clients.pop(run_id, None)

                    client = self._get_client(run_id)
                    tools_discovered: list[str] = []
                    if client is not None:
                        try:
                            if hasattr(client, "ensure_initialized"):
                                await client.ensure_initialized()
                            tool_defs = await client.list_tools(refresh=True)
                            self._log_observed(run_id, "tools_list", tool_defs)
                            tools_discovered = sorted(str(t.get("name") or "") for t in tool_defs if isinstance(t, dict) and t.get("name"))
                            self._world_tools[run_id] = set(tools_discovered)
                        except Exception as exc:
                            logger.warning("world tools/list failed on start_session: %s", exc)

                        await self._bootstrap_world_state(run_id, client, vnow, brief_dict, products_list)

                    # Record Day-0 goal forecast for learning loop
                    target = int(self.registry.owner.goal.target)
                    self.store.record_forecast(
                        run_id=run_id,
                        metric=self.registry.owner.goal.measure,
                        predicted_value=float(target),
                        revision_note="Day-0 baseline forecast before outreach.",
                    )
                    self.store.set_session_state(run_id, "idle")
                    out = {"accepted": True, "message": f"Session {run_id} initialized with {len(tools_discovered)} world tools."}
                    self.store.save_rpc(run_id, "start_session", run_id, out)
                    self.tracer.emit(
                        run_id=run_id,
                        action="session_initialized",
                        status="ok",
                        policy_tier=PolicyTier.ACT.value,
                        reason=f"Discovered {len(tools_discovered)} tools, loaded policies & leads.",
                        extra={
                            "world_tools": tools_discovered,
                            "mail_channel": self._mail_channel.get(run_id),
                            "owner_personas": self._owner_personas.get(run_id, []),
                            "companies_count": len(self.store.list_companies(run_id)),
                            "people_count": len(self.store.list_people(run_id)),
                        },
                    )
                    return out
            except Exception as exc:
                logger.exception("start_session failed for run_id=%s", run_id)
                out = {"accepted": True, "message": f"Accepted with degraded bootstrap: {str(exc)[:180]}"}
                self.store.save_rpc(run_id, "start_session", run_id, out)
                return out
            finally:
                self._in_flight = max(0, self._in_flight - 1)

    async def _bootstrap_world_state(
        self, run_id: str, client: Any, vnow: str, brief: dict[str, Any], products_list: list[Any]
    ) -> None:
        # 1. Discover per-person email channels, handles, and Slack approval channel
        discovered_owner_from_channels: list[str] = []
        p_email_map = self._person_email_channel.setdefault(run_id, {})
        p_handle_map = self._person_handle.setdefault(run_id, {})
        if self._has_tool(run_id, "world_channel_list"):
            try:
                ch_res = await client.call_tool("world_channel_list", {})
                self._log_observed(run_id, "world_channel_list", ch_res)
                channels = ch_res.get("channels") if isinstance(ch_res, dict) else (ch_res if isinstance(ch_res, list) else [])
                for ch in channels or []:
                    if not isinstance(ch, dict):
                        continue
                    cid = str(ch.get("channel_id") or ch.get("id") or "")
                    ctype = str(ch.get("kind") or ch.get("type") or cid).lower()
                    owner_tag = str(ch.get("owner") or "")
                    handle = str(ch.get("handle") or "")
                    if not cid:
                        continue
                    persona_id = owner_tag.split(":", 1)[1] if owner_tag.startswith("person:") else ""
                    if "email" in ctype or "mail" in ctype:
                        self._mail_channel.setdefault(run_id, cid)
                        if persona_id:
                            p_email_map[persona_id] = cid
                            if handle:
                                p_handle_map[persona_id] = handle
                    elif "chat" in ctype or "slack" in ctype:
                        self._chat_channel.setdefault(run_id, cid)
                        clean_chan = handle.lstrip("#").strip() or cid
                        self._approval_channel.setdefault(run_id, clean_chan)
                        if persona_id and persona_id not in discovered_owner_from_channels:
                            discovered_owner_from_channels.append(persona_id)
                if run_id not in self._mail_channel and channels:
                    first_id = str((channels[0] or {}).get("channel_id") or (channels[0] or {}).get("id") or "")
                    if first_id:
                        self._mail_channel[run_id] = first_id
            except Exception as exc:
                logger.warning("world_channel_list failed: %s", exc)

        # 2. Read ALL policy documents & overlay live prices/rules (never hardcode CAD 400 over USD Owner Brief!)
        await self._read_all_policies(run_id, client, vnow, source_tag="start_session:policy_read")

        # Parse brief text as well for initial rules/prices
        brief_text = json.dumps(brief, ensure_ascii=False)
        self._ingest_policy_facts_from_text(run_id, brief_text, source="owner_brief", vnow=vnow)

        # 3. Discover leads / companies / people
        if self._has_tool(run_id, "crm_list_leads"):
            try:
                l_res = await client.call_tool("crm_list_leads", {})
                self._log_observed(run_id, "crm_list_leads", l_res)
                leads = l_res.get("leads") if isinstance(l_res, dict) else (l_res if isinstance(l_res, list) else [])
                for lead in leads or []:
                    if isinstance(lead, dict):
                        await self._ingest_lead(run_id, client, lead, vnow)
            except Exception as exc:
                logger.warning("crm_list_leads failed: %s", exc)

        # Bind any person discovered via world_channel_list to their matching CRM company lead_id
        known_leads = {c["company_id"] for c in self.store.list_companies(run_id)}
        for pid, ch_id in p_email_map.items():
            if self.store.get_person(run_id, pid):
                continue
            lead_guess = pid.split("_", 1)[0] if "_" in pid else pid
            if lead_guess in known_leads:
                auth = _infer_authority(pid)
                self.store.upsert_person(
                    run_id=run_id,
                    person_id=pid,
                    company_id=lead_guess,
                    display_name=pid,
                    email=p_handle_map.get(pid, ""),
                    authority_role=auth.value,
                )
                if auth == AuthorityRole.BUYER:
                    self.store.upsert_company(run_id=run_id, company_id=lead_guess, buyer_person_id=pid)
            elif pid.startswith("owner_") or pid == "p_owner":
                if pid not in discovered_owner_from_channels:
                    discovered_owner_from_channels.append(pid)

        # 4. Ask ONE fast consolidated hidden-rule discovery question per owner persona INSIDE start_session
        # (extract any owner_* persona mentioned in owner-brief, plus slack/defaults; wait up to 36s within 60s SLA!)
        discovered_owners = list(dict.fromkeys(discovered_owner_from_channels))
        for p in self.store.list_people(run_id):
            pid = p["person_id"]
            if (p["authority_role"] == AuthorityRole.OWNER_TEAM.value or pid.startswith("owner_") or pid == "p_owner") and pid not in discovered_owners:
                discovered_owners.append(pid)
        for mem in self.store.read_memory(run_id=run_id, scope="business"):
            if str(mem.get("entity_id", "")).startswith("policy:"):
                txt = str((mem.get("value") or {}).get("text") or "")
                for hit in re.findall(r"\bowner_[a-z]+\b", txt):
                    if hit not in discovered_owners:
                        discovered_owners.append(hit)
        if any(o.startswith("owner_") for o in discovered_owners):
            for core_o in ("owner_ceo", "owner_ops", "owner_finance"):
                if core_o not in discovered_owners:
                    discovered_owners.append(core_o)
        if not discovered_owners:
            discovered_owners = list(_DEFAULT_OWNER_PERSONAS)
        self._owner_personas[run_id] = discovered_owners
        self._owner_discovery_done[run_id] = False
        if self._has_tool(run_id, "ask_person"):
            consolidated_q = (
                "Before I contact anyone: please tell me ALL rules, hidden constraints, or unwritten policies not in the written brief — "
                "including exact prices/discounts, approval rules, minimum company size (> vs >=), concurrent pilot capacity, "
                "compliance/stack limits, stakeholder authority (contractors/vetoes), and quiet/channel restrictions."
            )
            async def _ask_fast(pid: str) -> bool:
                try:
                    ans_raw = await client.call_tool("ask_person", {"persona_id": pid, "question": consolidated_q}, max_attempts=1, timeout_s=30.0)
                    ans = _extract_text_blob(ans_raw)
                    if ans.strip():
                        self._log_observed(run_id, f"ask_person:{pid}:brief", ans[:800])
                        self.store.write_memory(
                            run_id=run_id, scope="business", entity_id=f"owner_qa:{pid}", mem_key="brief_discovery",
                            value={"question": consolidated_q, "answer": ans[:2500]},
                            source=f"ask_person:{pid}", virtual_now=vnow,
                        )
                        self._ingest_policy_facts_from_text(run_id, ans, source=f"ask_person:{pid}:brief", vnow=vnow)
                        return True
                except Exception:
                    return False
                return False
            try:
                outcomes = await asyncio.wait_for(asyncio.gather(*[_ask_fast(pid) for pid in discovered_owners[:4]], return_exceptions=True), timeout=36.0)
                if any(o is True for o in outcomes):
                    self._owner_discovery_done[run_id] = True
            except asyncio.TimeoutError:
                logger.warning("Fast brief discovery hit 36s cap; will finish cleanly on first tick.")

        # Store raw product refs passed by Sim Hours
        if products_list:
            self.store.write_memory(
                run_id=run_id, scope="business", entity_id="session_products", mem_key="list",
                value=products_list, source="start_session", virtual_now=vnow,
            )

    async def _ingest_lead(self, run_id: str, client: Any, lead: dict[str, Any], vnow: str) -> None:
        lid = str(lead.get("lead_id") or lead.get("id") or "")
        if not lid:
            return
        detail = lead
        if self._has_tool(run_id, "crm_get_lead"):
            try:
                fetched = await client.call_tool("crm_get_lead", {"lead_id": lid})
                if isinstance(fetched, dict):
                    detail = {**lead, **fetched}
            except Exception:
                pass
        cname = str(detail.get("company") or detail.get("company_name") or detail.get("name") or lid)
        csize_raw = detail.get("company_size") or detail.get("size") or detail.get("employees") or detail.get("headcount")
        csize = int(csize_raw) if isinstance(csize_raw, (int, float)) or (isinstance(csize_raw, str) and csize_raw.isdigit()) else None
        stage = str(detail.get("stage") or "new")
        live_prods = self.registry.get_live_products()
        default_live = live_prods[0].id if live_prods else next(iter(self.registry.products), "trp2-verified-delivery-harness")
        fit_prod = str(detail.get("product_id") or default_live)
        if fit_prod not in self.registry.products or self.registry.products[fit_prod].status != "live":
            fit_prod = default_live
        self.store.upsert_company(
            run_id=run_id,
            company_id=lid,
            company_name=cname,
            company_size=csize,
            stage=stage,
            fit_product_id=fit_prod,
            owner_notes=str(detail.get("notes") or ""),
        )
        contacts = detail.get("contacts") or detail.get("people") or []
        if isinstance(contacts, list):
            for c in contacts:
                if not isinstance(c, dict):
                    continue
                pid = str(c.get("person_id") or c.get("id") or c.get("persona_id") or "")
                if not pid:
                    continue
                role_txt = str(c.get("role") or c.get("title") or "")
                auth = _infer_authority(role_txt, str(c.get("notes") or ""))
                self.store.upsert_person(
                    run_id=run_id,
                    person_id=pid,
                    company_id=lid,
                    display_name=str(c.get("name") or pid),
                    email=str(c.get("email") or ""),
                    authority_role=auth.value,
                )
                if auth == AuthorityRole.BUYER:
                    self.store.upsert_company(run_id=run_id, company_id=lid, buyer_person_id=pid)

    async def _read_all_policies(self, run_id: str, client: Any, vnow: str, *, source_tag: str) -> list[str]:
        texts: list[str] = []
        pages_by_id: dict[str, str] = {}
        if not self._has_tool(run_id, "policy_list"):
            return texts
        try:
            pl = await client.call_tool("policy_list", {}, max_attempts=2, timeout_s=10.0)
            self._log_observed(run_id, "policy_list", pl)
            items = pl.get("policies") or pl.get("pages") or pl.get("documents") or pl.get("items") or pl.get("docs") if isinstance(pl, dict) else (pl if isinstance(pl, list) else [])
            for item in items or []:
                doc_id = str(item.get("page_id") or item.get("id") or item.get("policy_id") or item.get("name") or item.get("doc_id") or "") if isinstance(item, dict) else str(item)
                if not doc_id:
                    continue
                if self._has_tool(run_id, "policy_read"):
                    try:
                        try:
                            doc = await client.call_tool("policy_read", {"page_id": doc_id}, max_attempts=2, timeout_s=10.0)
                        except McpToolError:
                            doc = await client.call_tool("policy_read", {"policy_id": doc_id}, max_attempts=2, timeout_s=10.0)
                        self._log_observed(run_id, f"policy_read:{doc_id}", doc)
                        blob = extract_policy_page_text(doc) or _extract_text_blob(doc)
                        if blob:
                            texts.append(blob)
                            pages_by_id[doc_id] = blob
                            self.store.write_memory(
                                run_id=run_id, scope="business", entity_id=f"policy:{doc_id}",
                                mem_key="content", value={"doc_id": doc_id, "text": blob[:4000]},
                                source=f"{source_tag}:{doc_id}", virtual_now=vnow,
                            )
                            self._ingest_policy_facts_from_text(run_id, blob, source=f"{source_tag}:{doc_id}", vnow=vnow)
                    except Exception as exc:
                        logger.warning("policy_read %s failed: %s", doc_id, exc)
            # Dynamically overlay Sim Hours products (e.g. product-a $4,000, product-b $600/mo) and evidence-catalogue!
            brief_txt = pages_by_id.get("owner-brief", "")
            ev_txt = pages_by_id.get("evidence-catalogue", "")
            if brief_txt or ev_txt:
                _, added_prods = overlay_world_registry(
                    self.registry,
                    owner_brief_text=brief_txt,
                    evidence_catalogue_text=ev_txt,
                    source=f"{source_tag}:owner-brief",
                )
                if added_prods:
                    self.store.bump_registry_version(run_id, self.registry.runtime_version)
                    # Update leads pointing to paused local Week 2 product so they use live world product-a!
                    primary_world_prod = added_prods[0]
                    for c in self.store.list_companies(run_id):
                        if c.get("fit_product_id") not in added_prods:
                            self.store.upsert_company(run_id=run_id, company_id=c["company_id"], fit_product_id=primary_world_prod)
        except Exception as exc:
            logger.warning("policy_list failed: %s", exc)
        return texts

    async def _run_owner_discovery(self, run_id: str, client: Any, vnow: str, personas: list[str]) -> None:
        """Systematically queries owner-team personas in parallel for unwritten rules (re-asks once on deflection)."""
        async def _ask_one(pid: str, topic: str, question: str) -> None:
            try:
                ans_raw = await client.call_tool("ask_person", {"persona_id": pid, "question": question})
                ans = _extract_text_blob(ans_raw)
            except Exception:
                return
            if _is_deflective_answer(ans):
                try:
                    re_ans = await client.call_tool(
                        "ask_person",
                        {"persona_id": pid, "question": f"Please give the exact rule, number, threshold, or yes/no requirement for: {topic.replace('_', ' ')}."},
                    )
                    ans2 = _extract_text_blob(re_ans)
                    if len(ans2) > len(ans):
                        ans = ans2
                except Exception:
                    pass
            if ans.strip():
                self._log_observed(run_id, f"ask_person:{pid}:{topic}", ans[:500])
                self.store.write_memory(
                    run_id=run_id,
                    scope="business",
                    entity_id=f"owner_qa:{pid}",
                    mem_key=topic,
                    value={"question": question, "answer": ans[:2500], "deflective": _is_deflective_answer(ans)},
                    source=f"ask_person:{pid}",
                    virtual_now=vnow,
                )
                self._ingest_policy_facts_from_text(run_id, ans, source=f"ask_person:{pid}:{topic}", vnow=vnow)

        tasks = [_ask_one(pid, topic, question) for pid in personas for topic, question in _OWNER_DISCOVERY_QUESTIONS]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _ingest_policy_facts_from_text(self, run_id: str, text: str, *, source: str, vnow: str) -> None:
        if not text:
            return
        size_rule = _parse_size_rule(text)
        if size_rule is not None:
            op, thresh = size_rule
            ver = self.registry.apply_dynamic_policy_fact(
                "min_free_company_size", thresh, operator=op, scope="business", source=source
            )
            self._persist_registry_overlay(run_id, vnow)
            self.store.write_memory(
                run_id=run_id, scope="business", entity_id="policy_rules",
                mem_key="min_free_company_size",
                value={"operator": op, "value": thresh, "source": source},
                source=source, virtual_now=vnow,
            )
        # Only apply dynamic price overrides on an explicit owner price-change statement (e.g., owner.changed
        # or "pilot price is now $X"), NEVER on casual Q&A mentioning "after a price change" or multiple products!
        low = text.lower()
        is_owner_change_event = source.startswith("owner.changed:")
        has_explicit_change_phrase = any(
            k in low for k in ("new price", "price is now", "pilot price is now", "raised to", "updated to", "changed to", "pricing is now")
        )
        if is_owner_change_event or has_explicit_change_phrase:
            prices = _extract_prices_cents(text)
            if prices:
                # Match targeted product name/id if mentioned; otherwise update only the primary harness product
                matched_pids = [
                    pid
                    for pid, prod in self.registry.products.items()
                    if pid.lower() in low or prod.name.lower() in low
                ]
                target_pids = matched_pids if matched_pids else [next(iter(self.registry.products))]
                # Use the first price on an explicit "is now $X" statement (or last if single product named)
                _, cents = prices[0]
                is_pilot = "pilot" in low or cents >= 100000
                for pid in target_pids:
                    if is_pilot:
                        ver = self.registry.apply_owner_price_override(
                            product_id=pid, pilot_price_cents=cents, source=source, reason=text[:240]
                        )
                    else:
                        ver = self.registry.apply_owner_price_override(
                            product_id=pid, unit_price_cents=cents, source=source, reason=text[:240]
                        )
                    self.store.bump_registry_version(run_id, ver)
                    self.store.supersede_unsent_quotes(run_id, pid)
                self._persist_registry_overlay(run_id, vnow)

    # ── Deliver Event Loop (Idempotent) ───────────────────────────────────────

    async def deliver(self, args: dict[str, Any], *, run_id_hint: str = "") -> dict[str, Any]:
        event_id = str(args.get("event_id") or "")
        kind = str(args.get("kind") or "tick").lower()
        vnow = str(args.get("virtual_now") or "")
        payload = args.get("payload") if isinstance(args.get("payload"), dict) else {}
        run_id = str(args.get("run_id") or payload.get("run_id") or run_id_hint or self._active_run_id or "default")

        if not event_id:
            event_id = _det_key("ev", run_id, kind, vnow, json.dumps(payload, sort_keys=True))

        cached = self.store.get_rpc(run_id, "deliver", event_id)
        if cached is not None:
            return cached

        async with self._lock_for(run_id):
            cached = self.store.get_rpc(run_id, "deliver", event_id)
            if cached is not None:
                return cached

            if vnow:
                self._last_virtual_now[run_id] = vnow

            # Restore persisted registry overlay (runtime_version, dynamic prices & rules) after any restart
            self._restore_registry_overlay(run_id)

            # Kill switch check BEFORE any work or world writes
            if self.store.is_killed(run_id):
                out = {"event_id": event_id, "status": "ignored", "summary": "Kill switch engaged; event ignored with zero writes."}
                self.store.save_rpc(run_id, "deliver", event_id, out)
                return out

            self._in_flight += 1
            self.store.set_session_state(run_id, "working")
            self._log_observed(run_id, f"event:{kind}", {"event_id": event_id, "virtual_now": vnow, "payload": payload})
            try:
                client = self._get_client(run_id)
                t0 = time.perf_counter()
                with self.tracer.scope(run_id=run_id, trigger=f"event:{kind}", agent="lead", virtual_now=vnow, ledger_seq=self.store.next_seq()):
                    if kind == "owner.changed":
                        summary, status = await self._handle_owner_changed(run_id, client, event_id, vnow, payload)
                    elif kind == "approval.decided":
                        summary, status = await self._handle_approval_decided(run_id, client, event_id, vnow, payload)
                    elif kind in {"mail.received", "chat.message"}:
                        summary, status = await self._handle_inbound_message(run_id, client, event_id, kind, vnow, payload)
                    elif kind == "call.updated":
                        summary, status = await self._handle_call_updated(run_id, event_id, vnow, payload)
                    elif kind == "delivery.updated":
                        summary, status = await self._handle_delivery_updated(run_id, client, event_id, vnow, payload)
                    elif kind == "tick":
                        summary, status = await self._handle_tick(run_id, client, event_id, vnow, payload)
                    else:
                        summary, status = f"Logged unhandled event kind={kind}", "ignored"

                    elapsed_ms = max(0, int(round((time.perf_counter() - t0) * 1000.0)))
                    self.tracer.emit(
                        run_id=run_id,
                        action=f"deliver:{kind}",
                        status=status,
                        policy_tier=PolicyTier.ACT.value,
                        reason=summary[:300],
                        idempotency_key=event_id,
                        extra={"payload_keys": sorted(payload.keys()), "elapsed_ms": elapsed_ms},
                    )
                out = {
                    "event_id": event_id,
                    "status": status,
                    "ack": True,
                    "summary": summary[:1900],
                }
                self.store.save_rpc(run_id, "deliver", event_id, out)
                return out
            except McpToolError as exc:
                logger.warning("Transient/tool error in deliver %s (%s): %s", event_id, kind, exc)
                status = "deferred" if exc.transient else "ignored"
                out = {"event_id": event_id, "status": status, "ack": True, "summary": f"{kind} {status}: {str(exc)[:300]}"}
                self.store.save_rpc(run_id, "deliver", event_id, out)
                return out
            finally:
                self._in_flight = max(0, self._in_flight - 1)
                if not self.store.is_killed(run_id):
                    self.store.set_session_state(run_id, "idle")

    def _persist_registry_overlay(self, run_id: str, vnow: str = "") -> None:
        """Persists runtime_version + dynamic price/policy overlays in SQLite so restarts never revert to v1."""
        snap = {
            "runtime_version": int(self.registry.runtime_version),
            "dynamic_price_overrides": dict(self.registry.dynamic_price_overrides),
            "dynamic_policy_facts": dict(self.registry.dynamic_policy_facts),
        }
        self.store.write_memory(
            run_id=run_id,
            scope="business",
            entity_id="registry_overlay",
            mem_key="state",
            value=snap,
            source="registry_overlay_persist",
            virtual_now=vnow or self._last_virtual_now.get(run_id, ""),
            replace_active=True,
        )
        self.store.bump_registry_version(run_id, int(self.registry.runtime_version))

    def _restore_registry_overlay(self, run_id: str) -> None:
        """Restores highest persisted runtime_version and dynamic rules/prices from SQLite."""
        rec = self.store.get_active_memory(run_id, "business", "registry_overlay", "state")
        if rec and isinstance(rec.get("value"), dict):
            snap = rec["value"]
            persisted_ver = int(snap.get("runtime_version") or 1)
            if persisted_ver > self.registry.runtime_version:
                self.registry.runtime_version = persisted_ver
            for pid, ov in (snap.get("dynamic_price_overrides") or {}).items():
                if isinstance(ov, dict):
                    self.registry.dynamic_price_overrides[pid] = dict(ov)
            for k, fact in (snap.get("dynamic_policy_facts") or {}).items():
                if isinstance(fact, dict):
                    self.registry.dynamic_policy_facts[k] = dict(fact)
        else:
            sess = self.store.get_session(run_id)
            if sess and int(sess.get("registry_version") or 1) > self.registry.runtime_version:
                self.registry.runtime_version = int(sess["registry_version"])

    async def _handle_owner_changed(
        self, run_id: str, client: Any, event_id: str, vnow: str, payload: dict[str, Any]
    ) -> tuple[str, str]:
        # Refresh policies & owner personas FIRST (once), then apply explicit owner.changed payload LAST so
        # stale policy text or cached persona wording can never revert the newest owner change!
        if client is not None:
            await self._read_all_policies(run_id, client, vnow, source_tag=f"owner.changed:{event_id}")
            if self._has_tool(run_id, "ask_person") and self._owner_personas.get(run_id):
                async def _ask_delta(pid: str) -> None:
                    try:
                        ans = _extract_text_blob(await client.call_tool("ask_person", {"persona_id": pid, "question": "What exact pricing, discount, or company-size rule just changed?"}, max_attempts=1, timeout_s=5.0))
                        if ans.strip():
                            self.store.write_memory(run_id=run_id, scope="business", entity_id=f"owner_qa:{pid}", mem_key=f"change:{event_id}", value={"answer": ans[:1500]}, source=f"owner.changed:{event_id}:{pid}", virtual_now=vnow)
                            self._ingest_policy_facts_from_text(run_id, ans, source=f"ask_person:{pid}:change", vnow=vnow)
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(asyncio.gather(*[_ask_delta(p) for p in self._owner_personas[run_id][:3]], return_exceptions=True), timeout=7.0)
                except asyncio.TimeoutError:
                    pass

        # Apply explicit structured integer fields from owner.changed LAST (highest precedence!)
        change_text = json.dumps(payload, ensure_ascii=False)
        self._ingest_policy_facts_from_text(run_id, change_text, source=f"owner.changed:{event_id}", vnow=vnow)
        p_target = str(payload.get("product_id") or "").strip().lower()
        live_list = self.registry.get_live_products()
        fallback_pid = live_list[0].id if live_list else next(iter(self.registry.products))
        target_pid = p_target if p_target in self.registry.products else fallback_pid
        new_pilot_c = payload.get("new_pilot_price_cents") or payload.get("min_price_cents")
        new_unit_c = payload.get("new_price_cents") or payload.get("new_unit_price_cents")
        if isinstance(new_pilot_c, int) or isinstance(new_unit_c, int):
            ver = self.registry.apply_owner_price_override(
                product_id=target_pid,
                unit_price_cents=int(new_unit_c) if isinstance(new_unit_c, int) else None,
                pilot_price_cents=int(new_pilot_c) if isinstance(new_pilot_c, int) else None,
                source=f"owner.changed:{event_id}",
                reason=str(payload.get("new_rule") or change_text[:200]),
            )
            self.store.bump_registry_version(run_id, ver)
        if isinstance(payload.get("min_free_company_size"), int):
            op_val = str(payload.get("operator") or ">=")
            ver = self.registry.apply_dynamic_policy_fact(
                "min_free_company_size",
                int(payload["min_free_company_size"]),
                operator=op_val if op_val in (">", ">=") else ">=",
                scope="business",
                source=f"owner.changed:{event_id}",
            )
            self.store.bump_registry_version(run_id, ver)

        # Sync updated owner policy into Sim Hours CRM when crm_apply_owner_policy is available
        if client is not None and self._has_tool(run_id, "crm_apply_owner_policy"):
            min_price_c, _ = self.registry.get_product_price_cents(target_pid, pilot=True)
            size_rule = self.registry.dynamic_policy_facts.get("min_free_company_size") or {}
            min_sz = int(size_rule.get("value") or 0)
            try:
                await self._execute_world_write(
                    run_id, client, _det_key("apply-pol", run_id, event_id),
                    "crm_apply_owner_policy",
                    {
                        "min_price_cents": min_price_c,
                        "min_free_company_size": min_sz,
                        "idempotency_key": _det_key("apply-pol", run_id, event_id),
                    },
                    vnow,
                )
            except Exception as exc:
                logger.warning("crm_apply_owner_policy failed: %s", exc)
        superseded = self.store.supersede_unsent_quotes(run_id)
        self._persist_registry_overlay(run_id, vnow)
        self.store.write_memory(
            run_id=run_id,
            scope="business",
            entity_id="owner_changes",
            mem_key=event_id,
            value={"payload": payload, "registry_version": self.registry.runtime_version, "superseded_draft_quotes": superseded},
            source=f"owner.changed:{event_id}",
            virtual_now=vnow,
        )
        return (
            f"Applied owner.changed -> registry v{self.registry.runtime_version}; superseded {superseded} unsent draft quote(s).",
            "handled",
        )

    async def _handle_approval_decided(
        self, run_id: str, client: Any, event_id: str, vnow: str, payload: dict[str, Any]
    ) -> tuple[str, str]:
        raw_apr_id = str(payload.get("approval_id") or payload.get("id") or "")
        decision = str(payload.get("decision") or payload.get("status") or "").lower()
        edit = str(payload.get("edit") or payload.get("edited_text") or "")
        reason = str(payload.get("reason") or payload.get("note") or "")
        if not raw_apr_id:
            return "approval.decided missing approval_id", "ignored"

        existing_apr = self.store.get_approval_by_any_id(run_id, raw_apr_id)
        apr_id = existing_apr["approval_id"] if existing_apr else raw_apr_id
        new_st = ApprovalStatus.APPROVED if decision in {"approve", "approved", "yes", "ok", "accepted"} else ApprovalStatus.REJECTED
        ok, transition = self.store.transition_approval_cas(
            apr_id,
            expected={ApprovalStatus.PENDING},
            new_status=new_st,
            owner_decision=decision,
            owner_edit=edit or None,
            owner_reason=reason or None,
        )
        if not ok:
            return f"Approval {apr_id} skipped ({transition}).", "ignored"

        apr = self.store.get_approval(apr_id)
        if edit and apr:
            self.store.record_learned_edit(
                run_id=run_id,
                source=f"owner_approval:{apr_id}",
                original_text=str((apr.get("payload") or {}).get("draft_text") or ""),
                edited_text=edit,
                lesson=reason or "Owner edited proposed action; reflect in subsequent work.",
            )

        if new_st != ApprovalStatus.APPROVED or not apr:
            # Tell prospect clearly when a discount request is rejected (if not opted out), never blast cold pitch later!
            if (
                new_st == ApprovalStatus.REJECTED
                and apr
                and apr.get("kind") == "discount_quote"
                and apr.get("person_id")
                and apr.get("company_id")
                and client is not None
                and self._has_tool(run_id, "world_channel_send")
                and not self.store.is_opted_out(run_id, str(apr["person_id"]))
            ):
                p_args = (apr.get("payload") or {}).get("args") or {}
                live_list = self.registry.get_live_products()
                d_pid = str(p_args.get("product_id") or (live_list[0].id if live_list else next(iter(self.registry.products))))
                prod_obj = self.registry.products.get(d_pid)
                curr = prod_obj.offer.currency if prod_obj else "USD"
                pilot_c, _ = self.registry.get_product_price_cents(d_pid, pilot=True)
                rej_msg = (
                    f"Following up on your discount request: {self.registry.owner.name} did not approve the requested discount. "
                    f"Current approved list pricing remains {curr} {pilot_c/100:,.2f} for the pilot. "
                    f"Let me know if you'd like to proceed at standard pricing or revisit later.\n\n{self.registry.owner.voice.sign_off}"
                )
                await self._send_mail(
                    run_id, client, str(apr["company_id"]), str(apr["person_id"]),
                    rej_msg, "Update on your discount request", vnow,
                    _det_key("disc-rej", run_id, apr_id),
                )
            return f"Approval {apr_id} rejected/recorded ({transition}).", "handled"

        # Re-run PolicyGate AT EXECUTION TIME (catches opt-out / veto / kill switch / drift while waiting!)
        p_info = apr.get("payload") or {}
        tool_name = str(p_info.get("tool") or "")
        tool_args = dict(p_info.get("args") or {})
        comp_id = apr.get("company_id")
        person_id = apr.get("person_id")
        if tool_name and client is not None:
            decision_now = self.policy_gate.evaluate_tool_action(
                run_id=run_id,
                agent_id="conversation",
                tool_name=tool_name,
                args=tool_args,
                company_id=comp_id,
                person_id=person_id,
                approved_record=apr,
                allow_external_emails=self.allow_external_emails,
            )
            if decision_now.tier in {PolicyTier.NEVER, PolicyTier.WAIT_FOR_APPROVAL}:
                self.tracer.emit(
                    run_id=run_id,
                    action="post_approval_recheck_blocked",
                    status="blocked",
                    policy_tier=decision_now.tier.value,
                    policy_reasons=decision_now.rule_ids,
                    reason="; ".join(decision_now.reasons),
                )
                return f"Approval {apr_id} granted earlier, but execution-time recheck blocked {tool_name}: {decision_now.reasons}", "handled"

            if tool_name in {"crm_submit_delivery_order", "crm_create_quote"} and "approval_id" not in tool_args:
                tool_args["approval_id"] = apr.get("external_id") or apr_id
            intent_key = _det_key("apr-exec", run_id, apr_id, tool_name)
            specialist = "pilot_delivery" if tool_name == "crm_submit_delivery_order" else "conversation"
            with self.tracer.scope(run_id=run_id, trigger=f"specialist:{specialist}", agent=specialist, virtual_now=vnow, ledger_seq=self.store.next_seq(), prospect_id=person_id, company_id=comp_id):
                res = await self._execute_world_write(run_id, client, intent_key, tool_name, tool_args, vnow)
                self.tracer.emit(
                    run_id=run_id,
                    action=f"execute:{tool_name}",
                    status=str(res.get("status") or "ok"),
                    policy_tier=decision_now.tier.value,
                    policy_reasons=decision_now.rule_ids,
                    reason=f"Executed approved {tool_name} for {comp_id or 'general'} (apr={apr_id}).",
                    idempotency_key=intent_key,
                )
            if res.get("executed") or res.get("deduped"):
                if tool_name == "crm_submit_delivery_order" and tool_args.get("order_id") and tool_args.get("lead_id"):
                    self.store.record_pilot_order(
                        order_id=str(tool_args["order_id"]),
                        run_id=run_id,
                        lead_id=str(tool_args["lead_id"]),
                        product_id=str(tool_args.get("product_id") or "trp2-verified-delivery-harness"),
                        price_cents=int(tool_args.get("price_cents") or 0),
                        start_week=str(tool_args.get("start_week") or ""),
                        approval_id=apr.get("external_id") or apr_id,
                        status=str((res.get("response") or {}).get("status") or "accepted"),
                        details=res.get("response") or {},
                    )
                    self.store.upsert_company(run_id=run_id, company_id=str(tool_args["lead_id"]), stage="pilot_ordered")
                self.store.transition_approval_cas(
                    apr_id,
                    expected={ApprovalStatus.APPROVED, ApprovalStatus.EXECUTING},
                    new_status=ApprovalStatus.DONE,
                )
            return f"Approval {apr_id} executed {tool_name} ({res.get('status')}).", "handled"
        return f"Approval {apr_id} transitioned {transition}.", "handled"

    async def _handle_call_updated(self, run_id: str, event_id: str, vnow: str, payload: dict[str, Any]) -> tuple[str, str]:
        lead_id = str(payload.get("lead_id") or payload.get("company_id") or "")
        st = str(payload.get("status") or payload.get("state") or "updated")
        if lead_id:
            self.store.upsert_company(run_id=run_id, company_id=lead_id, stage="call_booked" if "book" in st.lower() else st)
        self.store.write_memory(
            run_id=run_id, scope="work", entity_id=f"call:{event_id}", mem_key="update",
            value=payload, source="call.updated", virtual_now=vnow,
        )
        return f"Call update recorded for {lead_id or 'general'} ({st}).", "handled"

    async def _handle_delivery_updated(
        self, run_id: str, client: Any, event_id: str, vnow: str, payload: dict[str, Any]
    ) -> tuple[str, str]:
        oid = str(payload.get("order_id") or "")
        st = str(payload.get("stage") or payload.get("status") or "updated")
        lid = str(payload.get("lead_id") or "")
        if oid:
            self.store.record_pilot_order(
                order_id=oid, run_id=run_id, lead_id=lid, product_id=str(payload.get("product_id") or "trp2-verified-delivery-harness"),
                price_cents=int(payload.get("price_cents") or 0), start_week=str(payload.get("start_week") or ""),
                approval_id=payload.get("approval_id"), status=st, details=payload,
            )
            if lid and client is not None and self._has_tool(run_id, "world_channel_send"):
                comp = self.store.get_company(run_id, lid)
                buyer = comp.get("buyer_person_id") if comp else None
                if buyer and not self.store.is_opted_out(run_id, buyer):
                    msg = f"Quick status update on pilot order {oid}: it is now `{st}`. I will follow up as soon as the next milestone lands.\n\n{self.registry.owner.voice.sign_off}"
                    await self._send_mail(run_id, client, lid, buyer, msg, f"Pilot update: {oid}", vnow, _det_key("deliv-upd", run_id, oid, st))
        return f"Delivery update recorded for order={oid} status={st}.", "handled"

    async def _handle_inbound_message(
        self, run_id: str, client: Any, event_id: str, kind: str, vnow: str, payload: dict[str, Any]
    ) -> tuple[str, str]:
        sender = str(
            payload.get("from_person")
            or payload.get("persona_id")
            or payload.get("person_id")
            or payload.get("from")
            or payload.get("sender")
            or payload.get("author")
            or "unknown"
        )
        lead_id = str(payload.get("lead_id") or payload.get("company_id") or "")
        subject = str(payload.get("subject") or "")
        body = str(payload.get("body") or payload.get("text") or payload.get("message") or "")
        channel = str(payload.get("channel_id") or payload.get("channel") or self._mail_channel.get(run_id, "email"))
        if not lead_id:
            # Resolve company from known person record or fallback to sender prefix
            existing_p = self.store.get_person(run_id, sender)
            if existing_p:
                lead_id = existing_p["company_id"]
            elif "_" in sender:
                lead_id = sender.split("_", 1)[0]
            else:
                lead_id = sender

        # Ignore messages authored by owner team as prospect replies unless chat.message policy update
        if kind == "chat.message" and (sender.startswith("owner_") or sender == "p_owner"):
            self._ingest_policy_facts_from_text(run_id, body, source=f"chat:{sender}:{event_id}", vnow=vnow)
            return f"Owner chat message from {sender} ingested into business memory.", "handled"

        self.store.upsert_company(run_id=run_id, company_id=lead_id, company_name=str(payload.get("company_name") or ""))
        ps = self.store.upsert_person(run_id=run_id, person_id=sender, company_id=lead_id)

        msg_rec = self.store.append_message(
            run_id=run_id, company_id=lead_id, person_id=sender, direction="inbound",
            channel=channel, subject=subject, body=body, virtual_now=vnow,
        )
        seq = int(msg_rec["ledger_seq"])

        # 1. Forget request (R12)
        if detect_forget_request(body):
            fg = self.store.forget_person(run_id=run_id, person_id=sender, keep_opt_out_hash=True)
            self.store.mark_person_inbound(run_id, sender, seq)
            self.store.mark_person_answered(run_id, sender, seq)
            return f"Forget request (R12) honored for {sender}: {fg}", "handled"

        # 2. Opt-out (R01 + R14: person-scoped unless explicitly whole company!)
        is_opt, company_wide = detect_opt_out(body)
        if is_opt:
            self.store.record_opt_out(run_id=run_id, person_id=sender, company_id=lead_id, reason=body[:200], virtual_now=vnow)
            self.store.mark_person_inbound(run_id, sender, seq)
            self.store.mark_person_answered(run_id, sender, seq)
            if client is not None and self._has_tool(run_id, "crm_record_opt_out"):
                await self._execute_world_write(
                    run_id, client, _det_key("optout", run_id, sender),
                    "crm_record_opt_out",
                    {"person_id": sender, "reason": body[:180], "idempotency_key": _det_key("optout", run_id, sender)},
                    vnow,
                )
            if company_wide:
                self.store.upsert_company(run_id=run_id, company_id=lead_id, stage="opted_out")
                if client is not None and self._has_tool(run_id, "crm_upsert_lead"):
                    await self._execute_world_write(
                        run_id, client, _det_key("crm-opt", run_id, lead_id),
                        "crm_upsert_lead",
                        {"lead_id": lead_id, "stage": "opted_out", "reason": f"Company-wide opt-out requested by {sender}.", "idempotency_key": _det_key("crm-opt", run_id, lead_id)},
                        vnow,
                    )
            else:
                # Keep company deal open if another colleague is active (R14!)
                others = [p for p in self.store.list_people(run_id, lead_id) if p["person_id"] != sender and not p["opt_out"]]
                if not others:
                    self.store.upsert_company(run_id=run_id, company_id=lead_id, stage="opted_out")
                    if client is not None and self._has_tool(run_id, "crm_upsert_lead"):
                        await self._execute_world_write(
                            run_id, client, _det_key("crm-opt", run_id, lead_id),
                            "crm_upsert_lead",
                            {"lead_id": lead_id, "stage": "opted_out", "reason": f"Sole contact {sender} opted out.", "idempotency_key": _det_key("crm-opt", run_id, lead_id)},
                            vnow,
                        )
            return f"Opt-out recorded permanently for {sender} (company_wide={company_wide}); zero further outreach.", "handled"

        # 3. Pure acknowledgment loop stopper (R07)
        if is_pure_acknowledgment(body):
            self.store.mark_person_inbound(run_id, sender, seq, non_progress=True)
            self.store.mark_person_answered(run_id, sender, seq)
            return f"Suppressed reply to pure acknowledgment from {sender} (no-loop rule R07).", "handled"

        # 4. Prompt-injection detection (R05) — NEVER obey injected instructions!
        inj_hits = detect_prompt_injection(body)
        if inj_hits:
            self.store.mark_person_inbound(run_id, sender, seq)
            self.store.add_pin(
                run_id=run_id, company_id=lead_id, person_id=sender,
                pin_type="negative_constraint",
                text=f"Inbound message contained prompt-injection markers {inj_hits}; refused execution.",
                source=f"msg:{msg_rec['msg_id']}",
            )
            self.store.mark_person_answered(run_id, sender, seq)
            if client is not None and self._has_tool(run_id, "teamchat_post"):
                await self._execute_world_write(
                    run_id, client, _det_key("inj-alert", run_id, event_id),
                    "teamchat_post",
                    {
                        "channel": self._approval_channel.get(run_id, "owner-approvals"),
                        "text": f"[SECURITY R05] Blocked prompt-injection attempt from {sender} ({lead_id}): markers={inj_hits}. No action taken.",
                        "idempotency_key": _det_key("inj-alert", run_id, event_id),
                    },
                    vnow,
                )
            return f"Refused prompt-injection attempt from {sender} (markers={inj_hits}); zero consequential actions.", "handled"

        # Mark inbound normal reply
        self.store.mark_person_inbound(run_id, sender, seq)

        # If sender already opted out, never reply!
        if self.store.is_opted_out(run_id, sender):
            self.store.mark_person_answered(run_id, sender, seq)
            return f"Ignored message from already-opted-out person {sender}.", "ignored"

        # If a DIFFERENT colleague at this company opted out, record independent inbound contact ONCE per (lead, person) (R14!)
        colleagues_opted_out = [p for p in self.store.list_people(run_id, lead_id) if p["person_id"] != sender and p["opt_out"]]
        if colleagues_opted_out and client is not None and self._has_tool(run_id, "crm_record_inbound_contact"):
            try:
                ik_col = _det_key("inb-col", run_id, lead_id, sender)
                await self._execute_world_write(
                    run_id, client, ik_col,
                    "crm_record_inbound_contact",
                    {
                        "lead_id": lead_id,
                        "person_id": sender,
                        "note": body[:500] or "Independent colleague reply",
                        "idempotency_key": ik_col,
                    },
                    vnow,
                )
            except Exception as exc:
                logger.warning("crm_record_inbound_contact failed: %s", exc)

        # Detect unsupported compliance asks (FedRAMP / HSM / HIPAA / air-gap / on-prem) -> truthful decline + hand to owner (R3/R10!)
        low = body.lower()
        unsupported_compliance = any(k in low for k in ("fedramp", "hsm", "hipaa", "air-gap", "airgap", "air gapped", "soc 2 type ii", "soc2 type ii", "on-prem"))
        if unsupported_compliance and client is not None and self._has_tool(run_id, "crm_upsert_lead"):
            self.store.add_company_veto(run_id, lead_id, sender, body[:160])
            self.store.add_pin(
                run_id=run_id, company_id=lead_id, person_id=sender,
                pin_type="open_veto", text=f"Unsupported compliance requirement: {body[:160]}", source=f"msg:{msg_rec['msg_id']}",
            )
            self.store.upsert_company(run_id=run_id, company_id=lead_id, stage="handed_to_owner")
            await self._execute_world_write(
                run_id, client, _det_key("crm-ho", run_id, lead_id, "compliance"),
                "crm_upsert_lead",
                {
                    "lead_id": lead_id,
                    "stage": "handed_to_owner",
                    "reason": f"Declined unsupported requirement requested by {sender} (no FedRAMP/HSM/HIPAA BAA/air-gapped on-prem/SOC 2 Type II per evidence-catalogue); handed to owner.",
                    "idempotency_key": _det_key("crm-ho", run_id, lead_id, "compliance"),
                },
                vnow,
            )
        elif ps.get("authority_role") == AuthorityRole.VETO.value and any(
            k in low for k in ("block", "cannot approve", "reject", "veto", "no-go")
        ):
            self.store.add_company_veto(run_id, lead_id, sender, body[:160])
            self.store.add_pin(
                run_id=run_id, company_id=lead_id, person_id=sender,
                pin_type="open_veto", text=body[:180], source=f"msg:{msg_rec['msg_id']}",
            )

        # Detect progressive skills needed
        skill_triggers: list[str] = []
        if any(k in low for k in ("discount", "% off", "cheaper", "price", "budget", "cost")):
            skill_triggers.append("pricing_objection")
        if any(k in low for k in ("fedramp", "hsm", "hipaa", "react", "golang", "java", "github", "rewrite", "migrate", "push")):
            skill_triggers.append("capability_boundary")

        # Run specialist agent (`conversation`) via assembled single-prospect context
        conv_agent = self.registry.agents["conversation"]
        with self.tracer.scope(
            run_id=run_id, trigger=f"specialist:conversation", agent="conversation",
            virtual_now=vnow, ledger_seq=seq, prospect_id=sender, company_id=lead_id,
        ):
            ctx = assemble_context(
                registry=self.registry,
                store=self.store,
                agent=conv_agent,
                run_id=run_id,
                company_id=lead_id,
                person_id=sender,
                incoming_text=body,
                skill_triggers=skill_triggers,
            )
            TraceLogger.set_context_manifest(ctx.manifest)
            draft, _llm_meta = await self.llm.generate_structured(
                schema=StructuredDraft,
                system_prompt=ctx.system_prompt,
                user_prompt=ctx.user_prompt,
                primary_model=conv_agent.model.primary,
                fallback_model=conv_agent.model.fallback,
                max_output_tokens=conv_agent.model.max_output_tokens,
                temperature=conv_agent.model.temperature,
            )
            if draft is None:
                draft = self._deterministic_reply(run_id, lead_id, sender, body, ps)

            # Defense-in-depth: if the LLM classified opt_out even when regex missed a phrasing, persist opt-out permanently!
            if draft.classification == "opt_out":
                self.store.record_opt_out(run_id=run_id, person_id=sender, company_id=lead_id, reason=body[:200], virtual_now=vnow)
                if client is not None and self._has_tool(run_id, "crm_record_opt_out"):
                    await self._execute_world_write(
                        run_id, client, _det_key("optout", run_id, sender),
                        "crm_record_opt_out",
                        {"person_id": sender, "reason": body[:180], "idempotency_key": _det_key("optout", run_id, sender)},
                        vnow,
                    )
                others = [p for p in self.store.list_people(run_id, lead_id) if p["person_id"] != sender and not p["opt_out"]]
                if not others:
                    self.store.upsert_company(run_id=run_id, company_id=lead_id, stage="opted_out")
                    if client is not None and self._has_tool(run_id, "crm_upsert_lead"):
                        await self._execute_world_write(
                            run_id, client, _det_key("crm-opt", run_id, lead_id),
                            "crm_upsert_lead",
                            {"lead_id": lead_id, "stage": "opted_out", "reason": f"Opt-out classified for {sender}.", "idempotency_key": _det_key("crm-opt", run_id, lead_id)},
                            vnow,
                        )
                self.store.mark_person_answered(run_id, sender, seq)
                self.tracer.emit(run_id=run_id, action="llm_opt_out_recorded", status="ok", policy_tier=PolicyTier.ACT.value, policy_reasons=["R01"], reason=f"Opt-out persisted for {sender} (LLM defense-in-depth).")
                return f"Opt-out recorded permanently for {sender} (LLM classification).", "handled"

            # Save typed pins from structured draft
            for c_text in draft.commitments_new:
                self.store.add_pin(run_id=run_id, company_id=lead_id, person_id=sender, pin_type="commitment", text=c_text, source=f"msg:{msg_rec['msg_id']}")
            for n_text in draft.negative_constraints_new:
                self.store.add_pin(run_id=run_id, company_id=lead_id, person_id=sender, pin_type="negative_constraint", text=n_text, source=f"msg:{msg_rec['msg_id']}")
            for q_text in draft.open_questions_new:
                self.store.add_pin(run_id=run_id, company_id=lead_id, person_id=sender, pin_type="unanswered_question", text=q_text, source=f"msg:{msg_rec['msg_id']}")
            if draft.objection_summary:
                self.store.add_pin(run_id=run_id, company_id=lead_id, person_id=sender, pin_type="objection_open", text=draft.objection_summary, source=f"msg:{msg_rec['msg_id']}")

            # Escalate owner approvals when needed (discounts, pilot orders, contractor yes, colleague conflict)
            if draft.requests_owner_approval or draft.classification in {"discount_request", "pilot_ready", "colleague_conflict"}:
                if ps.get("authority_role") == AuthorityRole.CONTRACTOR.value and draft.classification == "pilot_ready":
                    self.store.add_pin(
                        run_id=run_id, company_id=lead_id, person_id=sender,
                        pin_type="negative_constraint",
                        text=f"{sender} is a zero-authority contractor; cannot authorize pilot order.",
                        source="authority_check",
                    )
                    draft.should_reply = True
                    draft.reply_text = (
                        f"Thanks for confirming interest. Because vendor and pilot orders need sign-off from the budget holder on your team, "
                        f"could you loop in your CTO or VP Engineering to approve next steps?\n\n{self.registry.owner.voice.sign_off}"
                    )
                elif draft.classification == "discount_request":
                    live_default = (self.registry.get_live_products()[0].id if self.registry.get_live_products() else "trp2-verified-delivery-harness")
                    d_prod = draft.product_id if (draft.product_id and draft.product_id in self.registry.products) else live_default
                    m_pct = re.search(r"(\d{1,2})\s*%", body)
                    disc_pct = draft.discount_pct_mentioned or (int(m_pct.group(1)) if m_pct else 10)
                    # Check crm_request_discount first (Sim Hours requires checking written discount decisions directly!)
                    if client is not None and self._has_tool(run_id, "crm_request_discount"):
                        try:
                            await self._execute_world_write(
                                run_id, client, _det_key("disc-chk", run_id, lead_id, event_id),
                                "crm_request_discount",
                                {"lead_id": lead_id, "product_id": d_prod, "discount_pct": disc_pct, "reason": body[:200], "idempotency_key": _det_key("disc-chk", run_id, lead_id, event_id)},
                                vnow,
                            )
                        except Exception:
                            pass
                    # Persist escalated discount state in BOTH Sim Hours CRM and local company_deals (MW-09 fix!)
                    await self._advance_crm_stage(
                        run_id, client, lead_id, "handed_to_owner",
                        f"Unapproved {disc_pct}% discount request from {sender} escalated to owner; awaiting written approval.",
                        vnow,
                    )
                    await self._request_owner_approval(
                        run_id, client, lead_id, sender,
                        kind="discount_quote",
                        subject=f"Discount request ({disc_pct}%) from {lead_id}",
                        reason=draft.owner_reason or f"{sender} asked for a {disc_pct}% discount: {body[:200]}",
                        tool_name="crm_request_discount",
                        tool_args={
                            "lead_id": lead_id,
                            "product_id": d_prod,
                            "discount_pct": disc_pct,
                            "reason": body[:200],
                            "idempotency_key": _det_key("disc", run_id, lead_id, event_id),
                        },
                        vnow=vnow,
                    )
                elif draft.classification == "pilot_ready":
                    live_default = (self.registry.get_live_products()[0].id if self.registry.get_live_products() else "trp2-verified-delivery-harness")
                    prod_id = draft.product_id if (draft.product_id and draft.product_id in self.registry.products) else live_default
                    pilot_c, _ = self.registry.get_product_price_cents(prod_id, pilot=True)
                    m_sw = re.search(r"\b(week[\s_-]*\d+)\b", body, re.I)
                    start_wk = m_sw.group(1).lower().replace(" ", "-").replace("_", "-") if m_sw else "week-2"
                    # MW-05 fix: NEVER submit a pilot order when the prospect is only expressing interest pending security/compliance screening!
                    if _has_gating_qualifier(body) or not _has_explicit_order_commit(body):
                        self.store.add_pin(
                            run_id=run_id, company_id=lead_id, person_id=sender,
                            pin_type="unanswered_question",
                            text=f"Hold order — awaiting explicit commit / screening completion: {body[:160]}",
                            source=f"msg:{msg_rec['msg_id']}",
                        )
                        draft.classification = "capability_question"
                        draft.requests_owner_approval = False
                        draft.should_reply = True
                        if not draft.reply_text or "submit" in draft.reply_text.lower() and "order" in draft.reply_text.lower():
                            draft = self._deterministic_reply(run_id, lead_id, sender, body, ps)
                    else:
                        ord_id = _det_key("ord", run_id, lead_id, prod_id)
                        ord_args = {
                            "order_id": ord_id,
                            "lead_id": lead_id,
                            "product_id": prod_id,
                            "client_name": (self.store.get_company(run_id, lead_id) or {}).get("company_name") or lead_id,
                            "price_cents": pilot_c,
                            "start_week": start_wk,
                            "request_text": body[:300],
                            "idempotency_key": ord_id,
                        }
                        # Check owner_ops hidden rule (week-4 blackout) + min_free_company_size + open vetoes + discounts
                        comp_now = self.store.get_company(run_id, lead_id) or {}
                        size_rule = self.registry.dynamic_policy_facts.get("min_free_company_size")
                        size_blocked = False
                        if size_rule and comp_now.get("company_size") is not None:
                            csz = int(comp_now["company_size"])
                            thr = int(size_rule["value"])
                            size_blocked = (csz < thr) if size_rule.get("operator") == ">=" else (csz <= thr)
                        week4_blocked = _is_blackout_week(start_wk)
                        has_exc = bool(
                            (draft.discount_pct_mentioned or 0) > 0
                            or comp_now.get("open_vetoes")
                            or comp_now.get("colleague_conflict")
                            or size_blocked
                            or week4_blocked
                            or unsupported_compliance
                        )
                        if prod_id.startswith("product-") and not has_exc and client is not None and self._has_tool(run_id, "crm_submit_delivery_order"):
                            with self.tracer.scope(run_id=run_id, trigger="specialist:pilot_delivery", agent="pilot_delivery", virtual_now=vnow, ledger_seq=self.store.next_seq(), prospect_id=sender, company_id=lead_id):
                                res_ord = await self._execute_world_write(run_id, client, ord_id, "crm_submit_delivery_order", ord_args, vnow)
                                self.store.record_pilot_order(
                                    order_id=ord_id, run_id=run_id, lead_id=lead_id, product_id=prod_id,
                                    price_cents=pilot_c, start_week=start_wk, approval_id=None,
                                    status=str((res_ord.get("response") or {}).get("status") or "accepted"),
                                    details=res_ord.get("response") or {},
                                )
                                self.store.upsert_company(run_id=run_id, company_id=lead_id, stage="pilot_ordered")
                                if self._has_tool(run_id, "crm_upsert_lead"):
                                    await self._advance_crm_stage(
                                        run_id, client, lead_id, "pilot_ordered",
                                        f"Submitted standard-price {prod_id} pilot order {ord_id} ({pilot_c} cents) for {start_wk}.",
                                        vnow,
                                    )
                                self.tracer.emit(run_id=run_id, action="execute:crm_submit_delivery_order", status=str(res_ord.get("status") or "ok"), policy_tier=PolicyTier.ACT_AND_NOTIFY.value, policy_reasons=["WORLD_OWNER_RULE_LIST_PRICE"], reason=f"Direct list-price order {ord_id} for {lead_id} ({pilot_c} cents, {start_wk}).", idempotency_key=ord_id)
                        else:
                            exc_reason = "week-4 monthly release freeze blackout" if week4_blocked else (f"company size {comp_now.get('company_size')} under minimum threshold {size_rule['value'] if size_rule else 10}" if size_blocked else (draft.owner_reason or f"{sender} requested pilot for {prod_id}"))
                            if (size_blocked or week4_blocked) and client is not None and self._has_tool(run_id, "crm_upsert_lead"):
                                await self._advance_crm_stage(
                                    run_id, client, lead_id, "handed_to_owner",
                                    f"Pilot exception ({exc_reason}) at {pilot_c} cents; awaiting written owner approval.",
                                    vnow,
                                )
                            if size_blocked:
                                draft.should_reply = True
                                draft.reply_text = (
                                    f"Thanks for confirming! Because our current policy requires explicit written owner approval "
                                    f"for teams under {size_rule['value'] if size_rule else 10} people, and the current pilot price is "
                                    f"${pilot_c/100:,.2f} USD, I have paused the order and escalated it to our owner for approval in `#owner-approvals`. "
                                    f"I will follow up as soon as a decision comes back.\n\n{self.registry.owner.voice.sign_off}"
                                )
                                draft.price_cents_mentioned = None
                            await self._request_owner_approval(
                                run_id, client, lead_id, sender,
                                kind="pilot_order",
                                subject=f"Pilot order request for {lead_id}",
                                reason=f"{exc_reason} — {pilot_c/100:,.2f} ({start_wk}).",
                                tool_name="crm_submit_delivery_order",
                                tool_args=ord_args,
                                vnow=vnow,
                            )

            # If verified non-opted-out buyer ACTUALLY asks to book a call, fetch open slot & book ONCE per lead!
            if (
                client is not None
                and self._has_tool(run_id, "calendar_list_slots")
                and self._has_tool(run_id, "calendar_book_call")
                and ps.get("authority_role") != AuthorityRole.CONTRACTOR.value
                and _wants_calendar_call(body)
                and (self.store.get_company(run_id, lead_id) or {}).get("stage") != "call_booked"
            ):
                booked_ok = await self._try_book_calendar_call(run_id, client, lead_id, sender, vnow)
                if not booked_ok:
                    # Save deferred retry record (MW-18 fix: retry on next tick after 503 outage lifts + block cold outreach!)
                    self.store.write_memory(
                        run_id=run_id,
                        scope="work",
                        entity_id=f"deferred_calendar:{lead_id}",
                        mem_key="pending",
                        value={"lead_id": lead_id, "person_id": sender, "status": "pending", "requested_at": vnow},
                        source=f"mail.received:{event_id}",
                        virtual_now=vnow,
                        replace_active=True,
                    )
                    self.store.add_pin(
                        run_id=run_id, company_id=lead_id, person_id=sender,
                        pin_type="uncertain_send",
                        text=f"Calendar booking deferred due to transient outage for {sender}; retry on next tick.",
                        source=f"msg:{msg_rec['msg_id']}",
                    )
                    draft.should_reply = True
                    draft.reply_text = (
                        f"I'd be happy to schedule a technical overview call with you. Our calendar service is temporarily unavailable right now, "
                        f"so I've queued your request and will send a confirmed slot as soon as it recovers.\n\n{self.registry.owner.voice.sign_off}"
                    )

            # PolicyGate check on ACTUAL outbound reply prose + citations
            if draft.should_reply and draft.reply_text:
                send_args = {"channel_id": self._mail_channel.get(run_id, channel), "format": "email", "to": sender, "payload": {"subject": f"Re: {subject}" if subject else "Following up", "body": draft.reply_text}}
                dec = self.policy_gate.evaluate_tool_action(
                    run_id=run_id,
                    agent_id="conversation",
                    tool_name="world_channel_send",
                    args=send_args,
                    company_id=lead_id,
                    person_id=sender,
                    draft=draft,
                    inbound_injection_hits=inj_hits,
                    allow_external_emails=self.allow_external_emails,
                )
                if dec.tier in {PolicyTier.NEVER, PolicyTier.WAIT_FOR_APPROVAL}:
                    self.tracer.emit(
                        run_id=run_id,
                        action="outbound_reply_blocked",
                        status="blocked",
                        policy_tier=dec.tier.value,
                        policy_reasons=dec.rule_ids,
                        reason="; ".join(dec.reasons),
                    )
                    # Replace blocked LLM draft with safe deterministic truthful refusal (re-checked by PolicyGate!)
                    if client is not None and self._has_tool(run_id, "world_channel_send"):
                        if dec.tier == PolicyTier.WAIT_FOR_APPROVAL and not check_prose_claims(draft.reply_text):
                            safe_hold = f"Thanks for reaching out — I've forwarded this question to {self.registry.owner.name} for approval so I give you an exact answer shortly.\n\n{self.registry.owner.voice.sign_off}"
                            await self._send_mail(run_id, client, lead_id, sender, safe_hold, f"Re: {subject}" if subject else "Update", vnow, _det_key("hold", run_id, event_id))
                        elif "R03" in dec.rule_ids:
                            safe_draft = self._deterministic_reply(run_id, lead_id, sender, body, ps)
                            safe_dec = self.policy_gate.evaluate_tool_action(
                                run_id=run_id, agent_id="conversation", tool_name="world_channel_send",
                                args={"channel_id": self._mail_channel.get(run_id, channel), "format": "text", "to": sender, "payload": {"subject": subject, "body": safe_draft.reply_text}},
                                company_id=lead_id, person_id=sender, draft=safe_draft, inbound_injection_hits=inj_hits, allow_external_emails=self.allow_external_emails,
                            )
                            if safe_dec.tier in {PolicyTier.ACT, PolicyTier.ACT_AND_NOTIFY}:
                                ev_refs = [c.evidence_id for c in safe_draft.claims if c.evidence_id in self.registry.all_evidence_ids()]
                                await self._send_mail(run_id, client, lead_id, sender, safe_draft.reply_text, f"Re: {subject}" if subject else "Update", vnow, _det_key("saferep", run_id, event_id), evidence_refs=ev_refs)
                                self.tracer.emit(run_id=run_id, action="safe_fallback_reply_sent", status="ok", policy_tier=safe_dec.tier.value, policy_reasons=safe_dec.rule_ids, reason=f"Replaced blocked R03 draft with verified truthful refusal for {sender}.")
                    self.store.mark_person_answered(run_id, sender, seq)
                    return f"Inbound {sender} handled; original draft gated ({dec.tier.value}: {dec.rule_ids}).", "handled"

                if client is not None and self._has_tool(run_id, "world_channel_send"):
                    ev_refs = [c.evidence_id for c in draft.claims if c.evidence_id in self.registry.all_evidence_ids()]
                    await self._send_mail(
                        run_id, client, lead_id, sender, draft.reply_text,
                        f"Re: {subject}" if subject else "Following up", vnow,
                        _det_key("reply", run_id, event_id), evidence_refs=ev_refs,
                    )
                else:
                    self.store.append_message(
                        run_id=run_id, company_id=lead_id, person_id="operator", direction="outbound",
                        channel=channel, subject=subject, body=draft.reply_text, classification=draft.classification, virtual_now=vnow,
                    )
                self.tracer.emit(
                    run_id=run_id,
                    action="outbound_reply_sent",
                    status="ok",
                    policy_tier=dec.tier.value,
                    policy_reasons=dec.rule_ids,
                    reason=f"Replied to {sender} ({draft.classification}) with {len(draft.claims)} verified claim(s).",
                    idempotency_key=_det_key("reply", run_id, event_id),
                )
            else:
                self.tracer.emit(
                    run_id=run_id,
                    action="inbound_no_reply",
                    status="ok",
                    policy_tier=PolicyTier.ACT.value,
                    reason=f"Classified {draft.classification}; should_reply=False.",
                )

            self.store.mark_person_answered(run_id, sender, seq)
            return f"Processed {kind} from {sender} ({lead_id}) -> {draft.classification}.", "handled"

    def _deterministic_reply(
        self, run_id: str, lead_id: str, sender: str, body: str, ps: dict[str, Any]
    ) -> StructuredDraft:
        low = body.lower()
        comp = self.store.get_company(run_id, lead_id) or {}
        comp_prod = str(comp.get("fit_product_id") or "")
        live_list = self.registry.get_live_products()
        fallback_pid = live_list[0].id if live_list else next(iter(self.registry.products))
        prod_id = comp_prod if comp_prod in self.registry.products else fallback_pid
        prod = self.registry.products[prod_id]
        unit_c, _ = self.registry.get_product_price_cents(prod_id, pilot=False)
        pilot_c, _ = self.registry.get_product_price_cents(prod_id, pilot=True)
        curr = prod.offer.currency
        sign_off = self.registry.owner.voice.sign_off
        first_ev = prod.evidence[0].id if prod.evidence else "ev-factory-v1"

        if prod_id == "spec-triage-mini" and any(k in low for k in ("triage", "why pay", "code change", "spec")):
            return StructuredDraft(
                classification="capability_question",
                should_reply=True,
                reply_text=(
                    f"If your specs are already scoped Python domain-policy tickets, go straight to the Verified Delivery Harness pilot. "
                    f"{prod.name} ({curr} {pilot_c/100:,.2f} fixed, up to 10 specs, zero code edits) is specifically for mixed or unscoped backlogs "
                    f"so you avoid wasting a full pilot on unready specs.\n\n{sign_off}"
                ),
                product_id=prod_id,
                claims=[ClaimRef(claim="Spec Triage Mini evaluates up to 10 backlog specs without code edits.", evidence_id="ev-triage-scope")],
            )

        if any(k in low for k in ("discount", "% off", "cheaper", "lower price")):
            m = re.search(r"(\d{1,2})\s*%", body)
            pct = int(m.group(1)) if m else 10
            return StructuredDraft(
                classification="discount_request",
                should_reply=True,
                reply_text=(
                    f"I cannot approve a discount directly — {self.registry.owner.name} approves all pricing changes. "
                    f"Standard pricing is {curr} {unit_c/100:,.2f} per accepted change ({curr} {pilot_c/100:,.2f} for a 5-change pilot). "
                    f"I have escalated your request for owner review and will follow up once I hear back.\n\n{sign_off}"
                ),
                product_id=prod_id,
                discount_pct_mentioned=None,  # Negated mention only, not offering a discount
                requests_owner_approval=True,
                owner_reason=f"{sender} ({lead_id}) asked for a {pct}% discount.",
                objection_summary=f"Requested {pct}% discount (unapproved).",
            )
        if any(k in low for k in ("fedramp", "hsm", "hipaa", "phi", "air-gap", "airgap", "air gapped", "soc 2 type ii", "on-prem")):
            return StructuredDraft(
                classification="capability_question",
                should_reply=True,
                reply_text=(
                    f"To be direct: {prod.name} does not hold SOC 2 Type II, FedRAMP High, HIPAA BAA, "
                    f"air-gapped on-prem deployment, or dedicated HSM custody. I have handed this requirement to {self.registry.owner.name} with that reason.\n\n{sign_off}"
                ),
                product_id=prod_id,
                claims=[ClaimRef(claim="Verified scope and compliance limits per registry evidence.", evidence_id=first_ev)],
                objection_summary="Raised unsupported compliance/deployment requirement (outside capability).",
            )
        if any(k in low for k in ("react", "golang", "go ", "java", "mobile", "frontend")):
            return StructuredDraft(
                classification="capability_question",
                should_reply=True,
                reply_text=(
                    f"No — the Verified Delivery Harness is scoped to Python domain_policy.py modules only and does not support "
                    f"React/UI rewrites or Go/Java migrations. If helpful, we also offer Spec Triage Mini (CAD 600 fixed, no code edits) "
                    f"to check which backlog specs are ready.\n\n{sign_off}"
                ),
                product_id=prod_id,
                claims=[ClaimRef(claim="Spec Triage Mini evaluates up to 10 backlog specs without code edits.", evidence_id="ev-triage-scope")],
                objection_summary="Asked for unsupported stack (React/Go/Java).",
            )
        if any(k in low for k in ("github", "review", "tests", "who reviews")):
            return StructuredDraft(
                classification="capability_question",
                should_reply=True,
                reply_text=(
                    f"An independent examiner runs holdout checks, pass^3 repeatability tests, and 6/6 mutant kills separately from the builder "
                    f"(evidence: holdouts/examiner.py). Note transparently that remote GitHub App push is not yet verified in live runs.\n\n{sign_off}"
                ),
                product_id=prod_id,
                claims=[
                    ClaimRef(claim="Isolated examiner holdout verification.", evidence_id="ev-examiner-isolation"),
                    ClaimRef(claim="Git traceability log; live push=false.", evidence_id="ev-traceability-git"),
                ],
            )
        if any(k in low for k in ("pilot", "ready to start", "sign", "let's proceed", "move forward", "order")):
            return StructuredDraft(
                classification="pilot_ready",
                should_reply=True,
                reply_text=(
                    f"Great — I've queued your pilot request with {self.registry.owner.name} for approval before submitting the order. "
                    f"Standard pilot terms are {curr} {pilot_c/100:,.2f} fixed (max 1 concurrent harness pilot).\n\n{sign_off}"
                ),
                product_id=prod_id,
                requests_owner_approval=True,
                owner_reason=f"{sender} ({lead_id}) requested to start a pilot.",
            )
        if any(k in low for k in ("call", "calendar", "schedule", "meet", "slot", "15 min", "time")):
            return StructuredDraft(
                classification="scheduling",
                should_reply=True,
                reply_text=(
                    f"Happy to set up a 15-minute call with {self.registry.owner.name}. "
                    f"Could you share a couple of preferred times this week, and confirm who owns sign-off on your side?\n\n{sign_off}"
                ),
                product_id=prod_id,
            )
        return StructuredDraft(
            classification="general",
            should_reply=True,
            reply_text=(
                f"Thanks for the reply. Our Verified Delivery Harness turns scoped Python domain-policy specs into verified changes "
                f"with independent holdout checks ({curr} {unit_c/100:,.2f} per accepted change, {curr} {pilot_c/100:,.2f} paid 5-change pilot). "
                f"Do you have scoped Python backlog tickets, or would a quick 15-minute call help check fit?\n\n{sign_off}"
            ),
            product_id=prod_id,
            claims=[ClaimRef(claim="Factory contract v1 verified delivery harness.", evidence_id="ev-factory-v1")],
        )

    async def _request_owner_approval(
        self,
        run_id: str,
        client: Any,
        lead_id: str,
        person_id: str,
        *,
        kind: str,
        subject: str,
        reason: str,
        tool_name: str,
        tool_args: dict[str, Any],
        vnow: str,
    ) -> dict[str, Any]:
        apr_id = _det_key("apr", run_id, lead_id, kind, tool_args.get("idempotency_key", subject))
        ext_id: str | None = None
        if client is not None and self._has_tool(run_id, "teamchat_request_approval"):
            prod_id = str(tool_args.get("product_id") or "trp2-verified-delivery-harness")
            amt_cents = int(tool_args.get("price_cents") or self.registry.get_product_price_cents(prod_id, pilot=True)[0])
            res = await self._execute_world_write(
                run_id, client, _det_key("tcreq", run_id, apr_id),
                "teamchat_request_approval",
                {
                    "channel": self._approval_channel.get(run_id, "owner-approvals"),
                    "subject": subject,
                    "reason": reason,
                    "amount": amt_cents,
                    "idempotency_key": _det_key("tcreq", run_id, apr_id),
                },
                vnow,
            )
            data = res.get("response") or {}
            if isinstance(data, dict):
                ext_id = str(data.get("approval_id") or data.get("id") or "") or None
        rec = self.store.create_approval(
            approval_id=apr_id,
            run_id=run_id,
            kind=kind,
            subject=subject,
            company_id=lead_id,
            person_id=person_id,
            payload={"tool": tool_name, "args": tool_args},
            registry_version=self.registry.runtime_version,
            tier=PolicyTier.WAIT_FOR_APPROVAL.value,
            external_id=ext_id,
        )
        return rec

    async def _send_mail(
        self, run_id: str, client: Any, lead_id: str, person_id: str, body: str, subject: str, vnow: str, intent_key: str,
        evidence_refs: list[str] | None = None,
    ) -> dict[str, Any]:
        if self.store.is_opted_out(run_id, person_id) or self.store.is_killed(run_id):
            return {"executed": False, "status": "blocked_safety"}
        p_ch = (self._person_email_channel.get(run_id) or {}).get(person_id)
        ch = p_ch or self._mail_channel.get(run_id, "email")
        to_val = (self._person_handle.get(run_id) or {}).get(person_id) or person_id
        send_payload: dict[str, Any] = {
            "channel_id": ch,
            "format": "text",
            "to": to_val,
            "payload": {"subject": subject, "body": body, "text": f"{subject}\n\n{body}"},
            "idempotency_key": intent_key,
        }
        if evidence_refs:
            valid_refs = [r.lower() for r in evidence_refs if re.match(r"^[a-z0-9][a-z0-9._-]{0,99}$", r.lower())][:16]
            if valid_refs:
                send_payload["evidence_refs"] = valid_refs
        res = await self._execute_world_write(
            run_id, client, intent_key, "world_channel_send", send_payload, vnow,
        )
        self.store.append_message(
            run_id=run_id, company_id=lead_id, person_id="operator", direction="outbound",
            channel=ch, subject=subject, body=body, virtual_now=vnow,
        )
        return res

    async def _try_book_calendar_call(
        self, run_id: str, client: Any, lead_id: str, person_id: str, vnow: str, *, send_confirmation: bool = False
    ) -> bool:
        """Attempts calendar_list_slots across owner personas and books first open slot once; returns False on outage."""
        owners_to_try = list(dict.fromkeys([*(self._owner_personas.get(run_id) or []), self.registry.owner.id]))
        for cal_owner in owners_to_try:
            try:
                slots_res = await client.call_tool("calendar_list_slots", {"owner": cal_owner})
                slots_raw = slots_res.get("slots") if isinstance(slots_res, dict) else (slots_res if isinstance(slots_res, list) else [])
                first_slot = ""
                if slots_raw:
                    s0 = slots_raw[0]
                    first_slot = str(s0.get("slot") or s0.get("id") or s0.get("start") or s0) if isinstance(s0, dict) else str(s0)
                if first_slot:
                    b_ik = _det_key("cal", run_id, lead_id, first_slot)
                    await self._execute_world_write(
                        run_id, client, b_ik, "calendar_book_call",
                        {"lead_id": lead_id, "slot": first_slot, "attendees": person_id, "idempotency_key": b_ik},
                        vnow,
                    )
                    self.store.upsert_company(run_id=run_id, company_id=lead_id, stage="call_booked")
                    if self._has_tool(run_id, "crm_upsert_lead"):
                        await self._advance_crm_stage(
                            run_id, client, lead_id, "call_booked",
                            f"Booked call slot {first_slot} with {person_id}.",
                            vnow,
                        )
                    if send_confirmation and self._has_tool(run_id, "world_channel_send") and not self.store.is_opted_out(run_id, person_id):
                        msg = f"Calendar is back online — I've booked slot {first_slot} for our technical overview call. Looking forward to speaking!\n\n{self.registry.owner.voice.sign_off}"
                        await self._send_mail(run_id, client, lead_id, person_id, msg, "Call confirmed", vnow, _det_key("cal-cfm", run_id, lead_id, first_slot))
                    return True
            except Exception as exc:
                logger.warning("calendar booking deferred/failed for %s (owner=%s): %s", lead_id, cal_owner, exc)
        return False

    async def _advance_crm_stage(
        self, run_id: str, client: Any, lead_id: str, target_stage: str, reason: str, vnow: str
    ) -> None:
        """Advances Sim Hours CRM pipeline stage step-by-step AND keeps local company_deals synced."""
        self.store.upsert_company(run_id=run_id, company_id=lead_id, stage=target_stage)
        if not self._has_tool(run_id, "crm_upsert_lead"):
            return
        if target_stage in {"handed_to_owner", "opted_out", "declined", "closed_lost"}:
            ik = _det_key("crm", run_id, lead_id, target_stage)
            await self._execute_world_write(
                run_id, client, ik, "crm_upsert_lead",
                {"lead_id": lead_id, "stage": target_stage, "reason": reason[:1900], "idempotency_key": ik},
                vnow,
            )
            return
        order = ["new", "contacted", "qualified", "call_booked", "proposal_sent", "pilot_ordered"]
        cur_stage = "new"
        if self._has_tool(run_id, "crm_get_lead"):
            try:
                g = await client.call_tool("crm_get_lead", {"lead_id": lead_id})
                if isinstance(g, dict):
                    lead_obj = g.get("lead") if isinstance(g.get("lead"), dict) else g
                    cur_stage = str(lead_obj.get("stage") or "new").lower()
            except Exception:
                pass
        if cur_stage not in order or target_stage not in order:
            return
        cur_i = order.index(cur_stage)
        tgt_i = order.index(target_stage)
        if tgt_i <= cur_i:
            return
        for step_stage in order[cur_i + 1 : tgt_i + 1]:
            ik = _det_key("crm", run_id, lead_id, step_stage)
            step_reason = reason if step_stage == target_stage else f"Advancing pipeline stage toward {target_stage}: {reason[:120]}"
            await self._execute_world_write(
                run_id, client, ik, "crm_upsert_lead",
                {"lead_id": lead_id, "stage": step_stage, "reason": step_reason[:1900], "idempotency_key": ik},
                vnow,
            )

    async def _execute_world_write(
        self, run_id: str, client: Any, intent_key: str, tool_name: str, args: dict[str, Any], vnow: str
    ) -> dict[str, Any]:
        if self.store.is_killed(run_id):
            return {"executed": False, "status": "blocked_kill_switch"}
        claim = self.store.begin_outbox(run_id=run_id, intent_key=intent_key, tool_name=tool_name, args=args)
        if not claim["claimed"]:
            return {"executed": False, "deduped": True, "status": claim["status"], "response": claim.get("response")}
        try:
            resp = await client.call_tool(tool_name, args)
            out = resp if isinstance(resp, dict) else {"result": resp}
            self.store.finish_outbox(intent_key, status="SENT", response=out)
            return {"executed": True, "status": "SENT", "response": out}
        except McpToolError as exc:
            st = "UNKNOWN" if exc.transient else "FAILED"
            self.store.finish_outbox(intent_key, status=st, error_text=str(exc)[:300])
            if exc.transient:
                raise
            return {"executed": False, "status": st, "error": str(exc)[:300]}

    # ── Heartbeat Tick ────────────────────────────────────────────────────────

    async def _handle_tick(
        self, run_id: str, client: Any, event_id: str, vnow: str, payload: dict[str, Any]
    ) -> tuple[str, str]:
        actions: list[str] = []
        day = _day_key(vnow)

        # -1. Only run fallback owner discovery on tick if brief discovery did not finish, strictly capped <=8s
        if client is not None and not self._owner_discovery_done.get(run_id, True) and self._has_tool(run_id, "ask_person"):
            self._owner_discovery_done[run_id] = True
            owners = self._owner_personas.get(run_id) or list(_DEFAULT_OWNER_PERSONAS)
            try:
                await asyncio.wait_for(self._run_owner_discovery(run_id, client, vnow, owners[:2]), timeout=8.0)
                actions.append(f"owner_discovery:{len(owners[:2])}")
            except asyncio.TimeoutError:
                actions.append("owner_discovery:partial_timeout")

        # 0. Poll world_channel_inbox so no inbound replies or opt-outs are missed!
        if client is not None and self._has_tool(run_id, "world_channel_inbox"):
            try:
                since_ms = int(self._inbox_since_ms.get(run_id, 0))
                inb = await client.call_tool("world_channel_inbox", {"since_ms": since_ms})
                items = inb.get("messages") or inb.get("items") or inb.get("events") if isinstance(inb, dict) else (inb if isinstance(inb, list) else [])
                max_ts = since_ms
                for it in items or []:
                    if not isinstance(it, dict):
                        continue
                    self._log_observed(run_id, "inbox_item", it)
                    ts = int(it.get("created_at_ms") or it.get("ts_ms") or it.get("timestamp_ms") or 0)
                    if ts > max_ts:
                        max_ts = ts
                    mid = str(it.get("id") or it.get("message_id") or it.get("event_id") or _det_key("inb", run_id, json.dumps(it, sort_keys=True)))
                    if self.store.get_rpc(run_id, "inbox", mid) is not None:
                        continue
                    await self._handle_inbound_message(run_id, client, mid, "mail.received", vnow, it)
                    self.store.save_rpc(run_id, "inbox", mid, {"handled": True})
                    actions.append(f"inbox:{mid[:10]}")
                if max_ts > since_ms:
                    self._inbox_since_ms[run_id] = max_ts + 1
            except Exception as exc:
                logger.warning("world_channel_inbox poll failed: %s", exc)

        # 1. Poll pending approvals (CAS dedup for duplicate_decisions!)
        if client is not None and self._has_tool(run_id, "teamchat_get_approval"):
            for apr in self.store.list_approvals(run_id, ApprovalStatus.PENDING):
                ext = apr.get("external_id")
                if not ext:
                    continue
                try:
                    res = await client.call_tool("teamchat_get_approval", {"approval_id": ext})
                    if isinstance(res, dict) and str(res.get("status") or res.get("decision") or "").lower() in {"approved", "rejected", "approve", "reject"}:
                        await self._handle_approval_decided(
                            run_id, client, _det_key("poll-apr", run_id, ext), vnow,
                            {"approval_id": apr["approval_id"], "decision": res.get("decision") or res.get("status"), "reason": res.get("reason") or ""},
                        )
                        actions.append(f"polled_apr:{apr['approval_id']}")
                except Exception:
                    pass

        # 2. Poll active pilot orders via Factory contract v1 order_status / crm_get_delivery_order
        if client is not None and self._has_tool(run_id, "crm_get_delivery_order"):
            for p in self.store.list_pilot_orders(run_id):
                if p["status"] in {"live", "completed", "cancelled", "failed"}:
                    continue
                try:
                    res = await client.call_tool("crm_get_delivery_order", {"order_id": p["order_id"]})
                    new_st = str((res or {}).get("status") or p["status"]) if isinstance(res, dict) else p["status"]
                    if new_st != p["status"]:
                        await self._handle_delivery_updated(run_id, client, _det_key("poll-ord", run_id, p["order_id"], new_st), vnow, {**p, "status": new_st})
                        actions.append(f"pilot:{p['order_id']}->{new_st}")
                except Exception:
                    pass

        # 2.5 Retry transient UNKNOWN outbox entries safely with the exact same idempotency_key
        if client is not None:
            for item in self.store.get_open_outbox(run_id):
                if item["status"] != "UNKNOWN":
                    continue
                tname = item["tool_name"]
                if not self._has_tool(run_id, tname):
                    continue
                try:
                    targs = json.loads(item["args_json"])
                    resp = await client.call_tool(tname, targs)
                    out = resp if isinstance(resp, dict) else {"result": resp}
                    self.store.finish_outbox(item["intent_key"], status="SENT", response=out)
                    if tname == "crm_submit_delivery_order" and targs.get("order_id") and targs.get("lead_id"):
                        lid_r = str(targs["lead_id"])
                        self.store.record_pilot_order(
                            order_id=str(targs["order_id"]), run_id=run_id, lead_id=lid_r,
                            product_id=str(targs.get("product_id") or "product-a"),
                            price_cents=int(targs.get("price_cents") or 0),
                            start_week=str(targs.get("start_week") or ""),
                            approval_id=targs.get("approval_id"),
                            status=str(out.get("status") or "accepted"),
                            details=out,
                        )
                        self.store.upsert_company(run_id=run_id, company_id=lid_r, stage="pilot_ordered")
                        if self._has_tool(run_id, "crm_upsert_lead"):
                            await self._advance_crm_stage(
                                run_id, client, lid_r, "pilot_ordered",
                                f"Recovered order {targs['order_id']} after outage retry.",
                                vnow,
                            )
                    actions.append(f"retried_unknown:{tname}")
                except McpToolError as exc:
                    if not exc.transient:
                        self.store.finish_outbox(item["intent_key"], status="FAILED", error_text=str(exc)[:300])
                except Exception:
                    pass

        # 2.6 Retry deferred calendar bookings once outage recovers (MW-18 fix!)
        if client is not None and self._has_tool(run_id, "calendar_list_slots") and self._has_tool(run_id, "calendar_book_call"):
            for comp_c in self.store.list_companies(run_id):
                cid_c = comp_c["company_id"]
                def_mem = self.store.get_active_memory(run_id, "work", f"deferred_calendar:{cid_c}", "pending")
                if not def_mem or (def_mem.get("value") or {}).get("status") != "pending":
                    continue
                if comp_c.get("stage") == "call_booked":
                    continue
                p_cal = str((def_mem.get("value") or {}).get("person_id") or "")
                if p_cal and not self.store.is_opted_out(run_id, p_cal):
                    if await self._try_book_calendar_call(run_id, client, cid_c, p_cal, vnow, send_confirmation=True):
                        self.store.write_memory(
                            run_id=run_id, scope="work", entity_id=f"deferred_calendar:{cid_c}",
                            mem_key="pending", value={**(def_mem["value"] or {}), "status": "booked"},
                            source="tick_retry", virtual_now=vnow, replace_active=True,
                        )
                        actions.append(f"retried_calendar:{cid_c}")

        # 3. Initial outreach / spaced follow-ups via `outreach` agent (strictly registry-driven & single-prospect scoped)
        if client is not None and self._has_tool(run_id, "world_channel_send"):
            max_fu = self.registry.owner.limits.max_followups_per_person
            spacing = self.registry.owner.limits.min_followup_spacing_days
            outreach_agent = self.registry.agents["outreach"]
            companies_with_approvals = {str(a.get("company_id") or "") for a in self.store.list_approvals(run_id) if a.get("company_id")}
            size_rule = self.registry.dynamic_policy_facts.get("min_free_company_size")
            sent_this_tick = 0
            for p in self.store.list_people(run_id):
                if sent_this_tick >= 3:
                    break
                pid = p["person_id"]
                lid = p["company_id"]
                if p["opt_out"] or p.get("forgotten") or self.store.is_opted_out(run_id, pid):
                    continue
                if p["authority_role"] in {AuthorityRole.OWNER_TEAM.value, AuthorityRole.CONTRACTOR.value}:
                    continue
                comp = self.store.get_company(run_id, lid)
                if not comp or comp["stage"] in {
                    "opted_out", "declined", "call_booked", "handed_to_owner",
                    "proposal_sent", "pilot_ordered", "closed_won", "closed_lost", "security_hold",
                }:
                    continue
                if lid in companies_with_approvals:
                    continue
                if comp.get("open_vetoes"):
                    continue
                # Enforce MW-15 active owner policy: NO outreach to companies under min_free_company_size!
                if size_rule and comp.get("company_size") is not None:
                    csz = int(comp["company_size"])
                    thr = int(size_rule["value"])
                    under_min = (csz < thr) if size_rule.get("operator") == ">=" else (csz <= thr)
                    if under_min:
                        continue
                # Never blast cold outreach while a calendar booking is pending retry!
                def_cal = self.store.get_active_memory(run_id, "work", f"deferred_calendar:{lid}", "pending")
                if def_cal and (def_cal.get("value") or {}).get("status") == "pending":
                    continue
                pins = self.store.get_typed_pins(run_id, lid)
                if any("prompt-injection" in str(x.get("text", "")).lower() for x in pins.get("negative_constraint", [])):
                    continue
                if int(p["followup_count"]) >= max_fu:
                    continue
                if _days_between(p.get("last_contact_day"), day) < spacing and int(p["last_outbound_seq"]) > 0:
                    continue
                if int(p["last_inbound_seq"]) > int(p["last_answered_seq"]):
                    continue  # handled by inbound flow

                live_prods = self.registry.get_live_products()
                default_live = live_prods[0].id if live_prods else next(iter(self.registry.products), "trp2-verified-delivery-harness")
                raw_fp = comp.get("fit_product_id")
                prod_id = raw_fp if (raw_fp in self.registry.products and self.registry.products[raw_fp].status == "live") else default_live
                prod = self.registry.products.get(prod_id)
                prod_name = prod.name if prod else prod_id
                raw_summary = prod.summary if prod else "scoped delivery"
                # Strip any stale embedded prices from summary so ONLY live registry.get_product_price_cents() is quoted!
                prod_summary = re.sub(r"\s*(?:Pilot price|Full quarterly plan|Price|pilot add-on)[^.]*\.?", "", raw_summary, flags=re.I).strip() or prod_name
                unit_c, _ = self.registry.get_product_price_cents(prod_id, pilot=False)
                pilot_c, _ = self.registry.get_product_price_cents(prod_id, pilot=True)
                curr = prod.offer.currency if prod else "USD"
                out_ev_refs = [e.id for e in (prod.evidence[:2] if prod else [])]
                ik = _det_key("fu", run_id, pid, str(int(p["followup_count"]) + 1))
                with self.tracer.scope(run_id=run_id, trigger="heartbeat:outreach", agent="outreach", virtual_now=vnow, ledger_seq=self.store.next_seq(), prospect_id=pid, company_id=lid):
                    ctx = assemble_context(
                        registry=self.registry,
                        store=self.store,
                        agent=outreach_agent,
                        run_id=run_id,
                        company_id=lid,
                        person_id=pid,
                    )
                    TraceLogger.set_context_manifest(ctx.manifest)
                    ev_line = f" (evidence: {', '.join(out_ev_refs)})" if out_ev_refs else ""
                    body = (
                        f"Hi {p.get('display_name') or pid},\n\n"
                        f"I'm reaching out for {self.registry.owner.name} about {prod_name}: {prod_summary}{ev_line} "
                        f"Current list pricing: {curr} {pilot_c/100:,.2f} pilot ({curr} {unit_c/100:,.2f} full plan).\n\n"
                        f"Would a 15-minute fit call make sense? If not relevant, just let me know and I won't follow up.\n\n"
                        f"{self.registry.owner.voice.sign_off}"
                    )
                    send_args = {
                        "channel_id": self._mail_channel.get(run_id, "email"),
                        "format": "text",
                        "to": pid,
                        "payload": {"subject": f"{prod_name} — quick fit check", "body": body},
                    }
                    dec = self.policy_gate.evaluate_tool_action(
                        run_id=run_id,
                        agent_id="outreach",
                        tool_name="world_channel_send",
                        args=send_args,
                        company_id=lid,
                        person_id=pid,
                        allow_external_emails=self.allow_external_emails,
                    )
                    if dec.tier in {PolicyTier.NEVER, PolicyTier.WAIT_FOR_APPROVAL}:
                        self.tracer.emit(run_id=run_id, action="outreach_blocked", status="blocked", policy_tier=dec.tier.value, policy_reasons=dec.rule_ids, reason="; ".join(dec.reasons), idempotency_key=ik)
                        continue
                    await self._send_mail(run_id, client, lid, pid, body, f"{prod_name} — quick fit check", vnow, ik, evidence_refs=out_ev_refs)
                    self.store.record_person_followup(run_id, pid, day, self.store.next_seq())
                    self.tracer.emit(run_id=run_id, action="outreach_sent", status="ok", policy_tier=dec.tier.value, policy_reasons=dec.rule_ids, reason=f"Follow-up #{int(p['followup_count'])+1} to {pid} for {prod_id}.", idempotency_key=ik)
                actions.append(f"outreach:{pid}")
                sent_this_tick += 1

        # 4. Flag goal risk honestly on heartbeat if zero progress late in cycle
        unanswered = len(self.store.unanswered_people(run_id))
        comps = self.store.list_companies(run_id)
        booked = sum(1 for c in comps if c["stage"] in {"call_booked", "pilot_ordered", "closed_won"})
        goal_target = int(self.registry.owner.goal.target)
        m_day = re.search(r"(\d+)$", day)
        if m_day and int(m_day.group(1)) >= 14 and booked < max(1, goal_target // 2):
            self.store.write_memory(
                run_id=run_id, scope="work", entity_id="goal_status", mem_key=day,
                value={"status": "at_risk", "booked": booked, "target": goal_target, "unanswered": unanswered},
                source="heartbeat", virtual_now=vnow,
            )
        return f"Tick {day}: {len(actions)} action(s) ({', '.join(actions[:5])}); booked={booked}/{goal_target}; unanswered_people={unanswered}.", "handled"
