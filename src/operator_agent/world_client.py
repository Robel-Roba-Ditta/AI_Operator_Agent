"""Async Streamable HTTP MCP client adapted from Week 2 AI_Harness (Semaphore widened 3 -> 16 to avoid contention)."""
from __future__ import annotations

import asyncio
import json
import random
import time
from typing import Any
from urllib.parse import urlparse

import httpx


class McpToolError(RuntimeError):
    def __init__(self, message: str, *, code: str | None = None, transient: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.transient = transient


def is_valid_mcp_url(url: str, *, allow_local_http: bool = False) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme == "https" and bool(parsed.netloc):
        return True
    if allow_local_http and parsed.scheme == "http" and bool(parsed.hostname):
        return True
    return False


def _looks_transient(msg: str) -> bool:
    low = msg.lower()
    return any(
        tok in low
        for tok in (
            "503", "502", "504", "429", "unavailable", "service_unavailable",
            "timeout", "timed out", "rate limit", "try again", "outage",
            "brownout", "degraded", "overloaded",
        )
    )


def _extract_tool_result(result: dict[str, Any]) -> Any:
    if "structuredContent" in result and result["structuredContent"] is not None:
        data = result["structuredContent"]
    else:
        content = result.get("content") or []
        texts = [str(item.get("text", "")) for item in content if isinstance(item, dict) and item.get("type") == "text"]
        joined = "\n".join(t for t in texts if t != "").strip()
        if not joined:
            data = result
        else:
            try:
                data = json.loads(joined)
            except json.JSONDecodeError:
                data = {"text": joined}

    if result.get("isError"):
        msg = data.get("error") or data.get("message") or str(data) if isinstance(data, dict) else str(data)
        code = data.get("code") if isinstance(data, dict) else None
        raise McpToolError(str(msg), code=str(code) if code else None, transient=_looks_transient(str(msg)))

    if isinstance(data, dict) and "ok" in data and ("data" in data or "error" in data):
        err_obj = data.get("error")
        if data.get("ok") is False or err_obj:
            if isinstance(err_obj, dict):
                code = str(err_obj.get("code") or "") or None
                msg = str(err_obj.get("message") or err_obj.get("error") or err_obj)
            else:
                code = str(err_obj) if err_obj else "tool_error"
                msg = str(err_obj or "Tool returned ok=false")
            raise McpToolError(msg, code=code, transient=_looks_transient(f"{code or ''} {msg}"))
        if data.get("data") is not None:
            data = data["data"]

    if isinstance(data, dict) and "status" in data and "tool" in data and ("response" in data or "result" in data):
        status_val = str(data.get("status") or "").lower()
        inner = data["response"] if "response" in data else data.get("result")
        if status_val in ("error", "unavailable", "failed") or (isinstance(inner, dict) and inner.get("error")):
            if isinstance(inner, dict):
                err = inner.get("error") or inner.get("message") or str(inner)
                code = str(inner.get("code") or inner.get("error") or status_val or "tool_error")
                http_st = str(inner.get("status") or "")
            else:
                err = str(inner or f"Service tool {status_val}")
                code = str(inner or status_val or "tool_error")
                http_st = ""
            raise McpToolError(str(err), code=code, transient=_looks_transient(f"{code} {err} {status_val} {http_st}"))
        if inner is not None:
            return inner
        return data

    if isinstance(data, dict) and data.get("error") and len(data) <= 3:
        err = str(data["error"])
        raise McpToolError(err, code=err, transient=_looks_transient(err))

    return data


class McpHttpClient:
    """Async Streamable HTTP MCP client supporting JSON/SSE responses, sessions, and bounded retries."""

    def __init__(
        self,
        mcp_url: str,
        bearer_token: str,
        *,
        timeout_s: float = 30.0,
        allow_local_http: bool = False,
        concurrency: int = 16,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.mcp_url = mcp_url
        self.bearer_token = bearer_token
        self.timeout_s = timeout_s
        self.allow_local_http = allow_local_http
        self._session_id: str | None = None
        self._initialized = False
        self._init_lock = asyncio.Lock()
        # Week 2 Attempt 4 lesson: avoid tight global Semaphore(3) bottleneck
        self._rpc_sem = asyncio.Semaphore(max(4, concurrency))
        self._req_id = 0
        self._tools_cache: list[dict[str, Any]] | None = None
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s, connect=10.0),
            limits=httpx.Limits(max_connections=max(16, concurrency + 4), max_keepalive_connections=16, keepalive_expiry=45.0),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _parse_rpc_response(self, resp: httpx.Response, expected_id: int | None) -> dict[str, Any]:
        ctype = resp.headers.get("content-type", "").lower()
        if "text/event-stream" in ctype:
            events: list[dict[str, Any]] = []
            for line in resp.text.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                payload_str = line[5:].strip()
                if not payload_str or payload_str == "[DONE]":
                    continue
                try:
                    parsed = json.loads(payload_str)
                    if isinstance(parsed, dict):
                        events.append(parsed)
                except json.JSONDecodeError:
                    continue
            for ev in events:
                if expected_id is not None and ev.get("id") == expected_id:
                    return ev
            if events:
                return events[-1]
            raise McpToolError("Empty SSE response from MCP server", transient=True)
        if not resp.text.strip():
            return {}
        return resp.json()

    async def _raw_post(self, payload: dict[str, Any], *, timeout_s: float | None = None) -> httpx.Response:
        if not is_valid_mcp_url(self.mcp_url, allow_local_http=self.allow_local_http):
            raise McpToolError(f"Refusing non-HTTPS MCP URL: {self.mcp_url}", code="invalid_url", transient=False)
        return await self._client.post(
            self.mcp_url,
            headers=self._headers(),
            json=payload,
            timeout=timeout_s or self.timeout_s,
        )

    async def ensure_initialized(self, *, force: bool = False) -> None:
        if self._initialized and not force:
            return
        async with self._init_lock:
            if self._initialized and not force:
                return
            self._session_id = None
            init_id = self._next_id()
            resp = await self._raw_post(
                {
                    "jsonrpc": "2.0",
                    "id": init_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "northstar-operator-agent", "version": "0.1.0"},
                    },
                }
            )
            if resp.status_code in (429, 502, 503, 504):
                raise McpToolError(f"MCP initialize HTTP {resp.status_code}", transient=True)
            resp.raise_for_status()
            sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
            if sid:
                self._session_id = sid
            data = self._parse_rpc_response(resp, init_id)
            if "error" in data:
                raise McpToolError(f"MCP initialize error: {data['error']}", transient=False)
            try:
                await self._raw_post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            except httpx.HTTPError:
                pass
            self._initialized = True

    async def list_tools(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        if self._tools_cache is not None and not refresh:
            return self._tools_cache
        data = await self._rpc_with_retry("tools/list", {}, max_attempts=4)
        tools = data.get("tools", []) if isinstance(data, dict) else []
        self._tools_cache = tools
        return tools

    async def tool_names(self, *, refresh: bool = False) -> set[str]:
        return {str(t.get("name", "")) for t in await self.list_tools(refresh=refresh) if isinstance(t, dict)}

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        max_attempts: int = 4,
        timeout_s: float | None = None,
        deadline_monotonic: float | None = None,
    ) -> Any:
        return await self._rpc_with_retry(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            max_attempts=max_attempts,
            timeout_s=timeout_s,
            extract_tool=True,
            deadline_monotonic=deadline_monotonic,
        )

    async def _rpc_with_retry(
        self,
        method: str,
        params: dict[str, Any],
        *,
        max_attempts: int = 4,
        timeout_s: float | None = None,
        extract_tool: bool = False,
        deadline_monotonic: float | None = None,
    ) -> Any:
        last_err: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            eff_timeout = timeout_s
            if deadline_monotonic is not None:
                rem = deadline_monotonic - time.monotonic()
                if rem <= 0.4 and last_err is not None:
                    raise last_err
                eff_timeout = min(eff_timeout or self.timeout_s, max(2.0, rem))
            try:
                is_long_poll = method == "tools/call" and params.get("name") == "endpoint_inbox_next"

                async def _send_once() -> tuple[int, httpx.Response]:
                    await self.ensure_initialized()
                    rid = self._next_id()
                    r = await self._raw_post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, timeout_s=eff_timeout)
                    if r.status_code in (400, 404) and self._session_id:
                        self._initialized = False
                        self._session_id = None
                        await self.ensure_initialized(force=True)
                        rid = self._next_id()
                        r = await self._raw_post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, timeout_s=eff_timeout)
                    return rid, r

                if is_long_poll:
                    req_id, resp = await _send_once()
                else:
                    async with self._rpc_sem:
                        req_id, resp = await _send_once()

                if resp.status_code in (429, 502, 503, 504):
                    raise McpToolError(f"HTTP {resp.status_code}: {resp.text[:250]}", code=f"http_{resp.status_code}", transient=True)
                if resp.status_code >= 400:
                    raise McpToolError(f"HTTP {resp.status_code}: {resp.text[:250]}", code=f"http_{resp.status_code}", transient=False)

                rpc = self._parse_rpc_response(resp, req_id)
                if "error" in rpc and rpc["error"] is not None:
                    err_obj = rpc["error"]
                    err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    err_code = str(err_obj.get("code", "")) if isinstance(err_obj, dict) else None
                    raise McpToolError(err_msg, code=err_code, transient=_looks_transient(err_msg))

                result = rpc.get("result")
                if not isinstance(result, dict):
                    return {"content": [], "raw": result}
                if extract_tool:
                    return _extract_tool_result(result)
                if result.get("isError"):
                    _extract_tool_result(result)
                return result
            except McpToolError as exc:
                last_err = exc
                if not exc.transient or attempt >= max_attempts:
                    raise
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_err = McpToolError(f"Transport error on {method}: {exc}", transient=True)
                if attempt >= max_attempts:
                    raise last_err from exc

            delay = min(3.0, 0.3 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.15)
            if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) <= delay + 1.0:
                raise last_err
            await asyncio.sleep(delay)

        assert last_err is not None
        raise last_err
