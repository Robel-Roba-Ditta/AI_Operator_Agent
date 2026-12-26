"""Optional FastAPI Streamable-HTTP MCP server for operator@1.0.0 with Standard Webhooks HMAC-SHA256 verification."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from operator_agent.operator_service import OperatorService


def verify_standard_webhook(secret: str, headers: dict[str, str], raw_body: bytes, *, max_skew_s: int = 300) -> tuple[bool, str]:
    """Verifies Standard Webhooks signature (webhook-id, webhook-timestamp, webhook-signature)."""
    if not secret:
        return True, "no_secret_configured"
    wh_id = headers.get("webhook-id", "")
    wh_ts = headers.get("webhook-timestamp", "")
    wh_sig = headers.get("webhook-signature", "")
    if not (wh_id and wh_ts and wh_sig):
        return False, "missing_headers"
    try:
        ts_int = int(wh_ts)
    except ValueError:
        return False, "bad_timestamp"
    if abs(int(time.time()) - ts_int) > max_skew_s:
        return False, "timestamp_skew"
    raw_secret = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
    try:
        key = base64.b64decode(raw_secret)
    except Exception:
        key = raw_secret.encode("utf-8")
    signed_content = f"{wh_id}.{wh_ts}.".encode("utf-8") + raw_body
    expected = base64.b64encode(hmac.new(key, signed_content, hashlib.sha256).digest()).decode("ascii")
    for candidate in wh_sig.split(" "):
        parts = candidate.strip().split(",", 1)
        if len(parts) == 2 and parts[0] == "v1" and hmac.compare_digest(parts[1], expected):
            return True, "ok"
    return False, "bad_signature"


def create_app(service: OperatorService, *, webhook_secret: str = "") -> FastAPI:
    app = FastAPI(title="Northstar Operator Agent (operator@1.0.0)", version="0.1.0")
    tools_meta = [
        {"name": "describe", "description": "Health check and contract metadata (operator@1.0.0).", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "start_session", "description": "Open a new sales operator session idempotently.", "inputSchema": {"type": "object", "required": ["run_id"]}},
        {"name": "deliver", "description": "Handle one virtual-time event idempotently.", "inputSchema": {"type": "object", "required": ["event_id", "kind"]}},
        {"name": "status", "description": "Return current operator agent state.", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "stop", "description": "Owner kill switch — halts all further world writes.", "inputSchema": {"type": "object", "required": ["stop_id"]}},
    ]

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return service.describe()

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> JSONResponse:
        raw = await request.body()
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        if webhook_secret:
            ok, reason = verify_standard_webhook(webhook_secret, hdrs, raw)
            if not ok:
                raise HTTPException(status_code=401, detail=f"invalid_webhook:{reason}")
        rpc = json.loads(raw.decode("utf-8") or "{}")
        rid = rpc.get("id")
        method = rpc.get("method", "")
        params = rpc.get("params") or {}
        if method == "initialize":
            result = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "northstar-operator-agent", "version": "0.1.0"},
            }
        elif method == "notifications/initialized":
            return JSONResponse({}, status_code=202)
        elif method == "tools/list":
            result = {"tools": tools_meta}
        elif method == "tools/call":
            tname = str(params.get("name") or "")
            args = dict(params.get("arguments") or {})
            wh_id = hdrs.get("webhook-id", "")
            if wh_id and tname == "deliver" and "event_id" not in args:
                args["event_id"] = wh_id
            out = await service.call_tool(tname, args, run_id_hint=str(args.get("run_id") or ""))
            result = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}], "structuredContent": out}
        else:
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Unknown method {method}"}}, status_code=200)
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result})

    return app
