"""
Per-session MCP endpoint (POST /mcp) for out-of-process agents such as
headless kiro-cli.

Each session gets a random bearer token bound to its live McpRuntime, so
every call still goes through McpServer.call (MCP grants, filesystem ACLs,
network wall) and is written to the session's tool-call log in-process.

ponytail: hand-rolled subset of MCP streamable HTTP (initialize, ping,
tools/list, tools/call) answered as plain JSON, no SSE stream and no
server-initiated notifications. Enough for tool-only servers; switch to
mcp.server.streamable_http_manager if we ever need resources/prompts or
progress notifications.
"""
from __future__ import annotations

import json
import secrets
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from agentos import __version__
from agentos.mcp.context import McpRuntime, McpServer, call_tool_logged, tool_index

_sessions: dict[str, tuple[McpRuntime, dict]] = {}


def register(runtime: McpRuntime, servers: list[McpServer]) -> str:
    token = secrets.token_urlsafe(32)
    _sessions[token] = (runtime, tool_index(servers))
    return token


def unregister(token: str) -> None:
    _sessions.pop(token, None)


def _lookup(request: Request) -> tuple[McpRuntime, dict] | None:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    for known, entry in list(_sessions.items()):
        if secrets.compare_digest(known, token):
            return entry
    return None


def _ok(msg_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _err(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


async def _dispatch(runtime: McpRuntime, index: dict, msg: dict) -> dict | None:
    method, msg_id, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if msg_id is None:  # notification (e.g. notifications/initialized)
        return None
    if method == "initialize":
        return _ok(msg_id, {
            "protocolVersion": params.get("protocolVersion", "2025-03-26"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "agentos", "version": __version__},
        })
    if method == "ping":
        return _ok(msg_id, {})
    if method == "tools/list":
        return _ok(msg_id, {"tools": [
            {"name": name, "description": tool.description, "inputSchema": tool.input_schema}
            for name, (_, tool) in index.items()
        ]})
    if method == "tools/call":
        entry = index.get(params.get("name", ""))
        if not entry:
            return _err(msg_id, -32602, f"unknown tool {params.get('name')}")
        server, tool = entry
        output, error = await call_tool_logged(runtime, server, tool.name, params.get("arguments"))
        text = error if error is not None else json.dumps(output)
        return _ok(msg_id, {"content": [{"type": "text", "text": text}], "isError": error is not None})
    return _err(msg_id, -32601, f"method not found: {method}")


async def mcp_endpoint(request: Request) -> Response:
    if request.method != "POST":
        return Response(status_code=405, headers={"allow": "POST"})
    entry = _lookup(request)
    if not entry:
        return JSONResponse({"error": "invalid or expired session token"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(_err(None, -32700, "parse error"), status_code=400)
    runtime, index = entry
    if isinstance(body, list):
        replies = [r for r in [await _dispatch(runtime, index, m) for m in body] if r]
        return JSONResponse(replies) if replies else Response(status_code=202)
    reply = await _dispatch(runtime, index, body)
    return JSONResponse(reply) if reply else Response(status_code=202)
