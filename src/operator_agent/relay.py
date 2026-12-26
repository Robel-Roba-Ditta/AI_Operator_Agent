"""Outbound Sim Hours /api/mcp/relay worker for operator@1.0.0 (no public URL required)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from operator_agent.config import OperatorConfig
from operator_agent.operator_service import OperatorService
from operator_agent.world_client import McpHttpClient

logger = logging.getLogger(__name__)

MAX_REPLY_BYTES = 63 * 1024


def _sanitize_json(val: Any) -> Any:
    if isinstance(val, str):
        return val.replace("\x00", "")
    if isinstance(val, list):
        return [_sanitize_json(v) for v in val]
    if isinstance(val, dict):
        return {str(k).replace("\x00", ""): _sanitize_json(v) for k, v in val.items()}
    return val


def _cap_output(output: dict[str, Any]) -> dict[str, Any]:
    clean = _sanitize_json(output)
    raw = json.dumps(clean).encode("utf-8")
    if len(raw) <= MAX_REPLY_BYTES:
        return clean
    if isinstance(clean.get("summary"), str):
        clean["summary"] = clean["summary"][:1000]
    raw = json.dumps(clean).encode("utf-8")
    if len(raw) <= MAX_REPLY_BYTES:
        return clean
    return {"ok": True, "truncated": True, "summary": json.dumps(clean)[:1000]}


class OperatorRelayWorker:
    """Connects outbound to https://simhours.10academy.org/api/mcp/relay and serves operator@1.0.0 tools."""

    def __init__(self, *, config: OperatorConfig, service: OperatorService, concurrency: int = 2) -> None:
        self.config = config
        self.service = service
        self.concurrency = max(1, min(4, concurrency))
        self.relay_url = f"{config.simhours_base_url}/api/mcp/relay"
        self.client = McpHttpClient(self.relay_url, config.simhours_relay_key, timeout_s=35.0, concurrency=8)
        self.reply_client = McpHttpClient(self.relay_url, config.simhours_relay_key, timeout_s=20.0, concurrency=8)
        self._stop_event = asyncio.Event()
        self._inflight: set[asyncio.Task[Any]] = set()
        self._seen_messages: set[str] = set()

    def stop(self) -> None:
        self._stop_event.set()

    async def run(self) -> None:
        if not self.config.simhours_relay_key:
            raise RuntimeError("SIMHOURS_RELAY_KEY is not configured")
        logger.info("Starting OperatorRelayWorker -> %s (pollers=%d)", self.relay_url, self.concurrency)
        while not self._stop_event.is_set():
            try:
                await asyncio.gather(self.client.ensure_initialized(), self.reply_client.ensure_initialized())
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Relay initialize failed (%s); retrying in 3s...", exc)
                await asyncio.sleep(3.0)

        pollers = [asyncio.create_task(self._poll_loop(i)) for i in range(self.concurrency)]
        keepalive = asyncio.create_task(self._keepalive_loop())
        try:
            await asyncio.gather(*pollers, keepalive)
        finally:
            keepalive.cancel()
            await asyncio.gather(self.client.aclose(), self.reply_client.aclose(), return_exceptions=True)

    async def _keepalive_loop(self) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(12.0)
            if self._stop_event.is_set():
                break
            try:
                await self.reply_client.list_tools(refresh=True)
            except Exception:
                pass

    async def _poll_loop(self, idx: int) -> None:
        while not self._stop_event.is_set():
            try:
                res = await self.client.call_tool("endpoint_inbox_next", {"wait_s": 20}, max_attempts=1, timeout_s=30.0)
                item = res.get("item") if isinstance(res, dict) else None
                if not item:
                    await asyncio.sleep(0.05)
                    continue
                message_id = str(item.get("message_id") or "")
                if not message_id:
                    await asyncio.sleep(0.05)
                    continue
                kind = str(item.get("kind") or "call").lower()
                tool = str(item.get("tool") or item.get("tool_name") or item.get("name") or "").lower()

                # Fast path for health/describe/status/stop (strict 5s/15s SLA!)
                if kind in {"health", "probe"} or (kind == "call" and tool in {"describe", "status", "stop"}):
                    await self._process_item(item)
                    try:
                        await self.reply_client.call_tool("endpoint_inbox_ack", {"message_id": message_id}, max_attempts=1, timeout_s=5.0)
                    except Exception:
                        pass
                    continue

                # Standard path: ack BEFORE doing work so item isn't redelivered at 30s!
                ack_res = await self.reply_client.call_tool("endpoint_inbox_ack", {"message_id": message_id}, max_attempts=3, timeout_s=10.0)
                if isinstance(ack_res, dict) and ack_res.get("acked") is False:
                    continue
                if message_id in self._seen_messages:
                    continue
                self._seen_messages.add(message_id)

                task = asyncio.create_task(self._process_item(item))
                self._inflight.add(task)
                task.add_done_callback(self._inflight.discard)
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[poller-%d] Relay error: %s", idx, exc)
                await asyncio.sleep(1.5)

    async def _process_item(self, item: dict[str, Any]) -> None:
        message_id = str(item.get("message_id") or "")
        kind = str(item.get("kind") or "call").lower()
        run_id_hint = str(item.get("run_id") or "")
        logger.info("Relay item message_id=%s kind=%s tool=%s run_id=%s", message_id, kind, item.get("tool"), run_id_hint)
        try:
            if kind == "health":
                output = self.service.describe()
            elif kind == "probe":
                tname = str(item.get("tool") or item.get("tool_name") or item.get("name") or "")
                if tname:
                    raw_args = item.get("args") or item.get("arguments") or item.get("input") or item.get("params") or {}
                    if isinstance(raw_args, str):
                        raw_args = json.loads(raw_args)
                    res = await self.service.call_tool(tname, dict(raw_args), run_id_hint=run_id_hint)
                    output = {"status": 200, "body": res}
                else:
                    output = {"status": 200, "body": {"ok": True, **self.service.describe()}}
            elif kind == "call":
                tname = str(item.get("tool") or item.get("tool_name") or item.get("name") or item.get("method") or "")
                raw_args = item.get("args") or item.get("arguments") or item.get("input") or item.get("params") or {}
                if isinstance(raw_args, str):
                    raw_args = json.loads(raw_args)
                output = await self.service.call_tool(tname, dict(raw_args), run_id_hint=run_id_hint)
            elif kind == "webhook":
                raw_body = item.get("body") if item.get("body") is not None else (item.get("payload") or {})
                if isinstance(raw_body, str):
                    raw_body = json.loads(raw_body)
                webhook_id = str(item.get("webhook_id") or message_id)
                await self.service.deliver(
                    {
                        "event_id": webhook_id,
                        "kind": str(raw_body.get("type") or item.get("type") or "webhook"),
                        "virtual_now": str(raw_body.get("timestamp") or ""),
                        "payload": raw_body.get("data") if isinstance(raw_body.get("data"), dict) else dict(raw_body),
                    },
                    run_id_hint=run_id_hint,
                )
                output = {}
            else:
                output = {"error": f"Unsupported relay kind: {kind}"}

            await self.reply_client.call_tool(
                "endpoint_reply",
                {"message_id": message_id, "output": _cap_output(output)},
                max_attempts=4,
                timeout_s=15.0,
            )
        except Exception as exc:
            logger.exception("Relay item failed message_id=%s", message_id)
            try:
                await self.reply_client.call_tool(
                    "endpoint_reply",
                    {"message_id": message_id, "error": {"code": "handler_error", "message": str(exc)[:400]}},
                    max_attempts=3,
                    timeout_s=10.0,
                )
            except Exception:
                pass
