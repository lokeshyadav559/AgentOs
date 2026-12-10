"""
LLM backend selection (api / endpoint / kiro), the per-session MCP HTTP
endpoint used by kiro-cli, and the session/inbox/cron fixes that came with it.
"""
import asyncio
import json
import os
import stat
import sys
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentos.domain.types import SessionManifest
from agentos.mcp import http as mcp_http
from agentos.mcp.context import McpRuntime
from agentos.mcp.index import servers_for_manifest
from agentos.runners.base import RunnerUnavailableError
from agentos.runners.routing import choose_runner
from agentos.services.scheduler import _cron_matches
from tests.helpers import client, make_context, new_project, wait_for


def _manifest(project_id="p1", connections=("agentos", "inbox")) -> SessionManifest:
    return SessionManifest(
        sessionId="s1", projectId=project_id, mcpConnections=list(connections),
        agent={"id": "a1", "name": "worker", "title": "Worker", "model": "m",
               "foundationalPrompt": "base", "rolePrompt": "role"},
    )


def _runtime(manifest, services=None, log=None, statuses=None) -> McpRuntime:
    async def on_tool(_sid, entry):
        (log if log is not None else []).append(entry)

    async def on_status(_sid, status):
        (statuses if statuses is not None else []).append(status)

    return McpRuntime(session_id="s1", manifest=manifest, services=services,
                      on_tool_call=on_tool, on_status=on_status)


# --- routing ---------------------------------------------------------------

def test_endpoint_backend_requires_url_and_key():
    with pytest.raises(RunnerUnavailableError, match="LLM_ENDPOINT"):
        choose_runner(agent_preference="inherit", model="x", backend="endpoint")
    choice = choose_runner(agent_preference="inherit", model="claude-opus-4", backend="endpoint",
                           endpoint_url="https://llm.example/", endpoint_api_key="k",
                           endpoint_model="gpt-x")
    assert choice["kind"] == "endpoint"
    assert choice["runner"].kind == "endpoint" and choice["runner"]._model == "gpt-x"


def test_kiro_backend_needs_cli_on_path(tmp_path):
    with pytest.raises(RunnerUnavailableError, match="not on PATH"):
        choose_runner(agent_preference="inherit", model="x", backend="kiro",
                      kiro_cli=str(tmp_path / "missing-kiro"))
    fake = tmp_path / "kiro-cli"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    choice = choose_runner(agent_preference="inherit", model="x", backend="kiro",
                           kiro_cli=str(fake), public_url="http://127.0.0.1:9999/")
    assert choice["kind"] == "kiro"
    assert choice["runner"]._mcp_url == "http://127.0.0.1:9999/mcp"


def test_unknown_backend_raises():
    with pytest.raises(RunnerUnavailableError, match="unknown LLM backend"):
        choose_runner(agent_preference="inherit", model="x", backend="nope")


# --- cron day-of-week ------------------------------------------------------

def test_cron_dow_uses_sunday_zero():
    sunday, monday = datetime(2026, 12, 13, 9, 0), datetime(2026, 12, 14, 9, 0)
    assert _cron_matches("0 9 * * 0", sunday)
    assert _cron_matches("0 9 * * 7", sunday)
    assert not _cron_matches("0 9 * * 0", monday)
    assert _cron_matches("0 9 * * 1-5", monday)


# --- inbox.ask blocks until answered ---------------------------------------

async def test_inbox_ask_blocks_until_reply():
    sent = {}

    async def send(**kw):
        sent.update(kw)
        return {"id": "m1"}

    async def noop(*a, **kw):
        return None

    statuses: list[str] = []
    services = SimpleNamespace(inbox=SimpleNamespace(send=send), activity=SimpleNamespace(emit=noop),
                               push=SimpleNamespace(notify=noop))
    rt = _runtime(_manifest(), services, statuses=statuses)
    inbox = next(s for s in servers_for_manifest(["inbox"]))
    call = asyncio.ensure_future(inbox.call(rt, "inbox.ask", {"body": "A or B?", "choices": ["A", "B"]}))
    await asyncio.sleep(0.05)
    assert not call.done() and statuses == ["waiting-inbox"]
    rt.inject_answer({"selectedChoiceId": "c1", "label": "A"})
    out = await asyncio.wait_for(call, 1)
    assert out["answer"]["label"] == "A" and statuses == ["waiting-inbox", "running"]


# --- MCP HTTP endpoint -----------------------------------------------------

@pytest.fixture
async def ctx(tmp_path, monkeypatch):
    c = await make_context(tmp_path, monkeypatch)
    yield c
    c["svc"].scheduler.stop()


async def test_mcp_endpoint_lists_and_calls_tools_with_token(ctx):
    p = await new_project(ctx)
    log: list[dict] = []
    manifest = _manifest(p["id"], connections=("agentos",))
    rt = _runtime(manifest, ctx["svc"], log=log)
    token = mcp_http.register(rt, servers_for_manifest(manifest.mcpConnections))
    hdr = {"authorization": f"Bearer {token}"}
    try:
        async with client(ctx) as c:
            assert (await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})).status_code == 401
            init = (await c.post("/mcp", headers=hdr, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"}})).json()
            assert init["result"]["protocolVersion"] == "2025-06-18"
            assert (await c.post("/mcp", headers=hdr, json={
                "jsonrpc": "2.0", "method": "notifications/initialized"})).status_code == 202

            tools = (await c.post("/mcp", headers=hdr, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/list"})).json()["result"]["tools"]
            by_name = {t["name"]: t for t in tools}
            assert by_name["tasks_set_status"]["inputSchema"]["required"] == ["status"]
            assert "fs_write" not in by_name  # ungranted server is absent

            res = (await c.post("/mcp", headers=hdr, json={
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "projects_meta", "arguments": {}}})).json()["result"]
            assert not res["isError"] and json.loads(res["content"][0]["text"])["project"]["id"] == p["id"]
            assert log[-1]["name"] == "projects.meta"

            res = (await c.post("/mcp", headers=hdr, json={
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "tasks_set_status", "arguments": {"status": "done"}}})).json()["result"]
            assert res["isError"] and "no task" in res["content"][0]["text"]
    finally:
        mcp_http.unregister(token)
    async with client(ctx) as c:
        assert (await c.post("/mcp", headers=hdr, json={"jsonrpc": "2.0", "id": 5, "method": "ping"})).status_code == 401


# --- session failure path --------------------------------------------------

async def test_session_fails_cleanly_when_runner_raises(ctx, monkeypatch):
    import agentos.runners.routing as routing_mod
    from agentos.runners.base import Runner, RunnerHandle

    class BoomHandle(RunnerHandle):
        destroyed = False

        @property
        def done(self):
            async def fail():
                raise RuntimeError("runner exploded")
            return fail()

        async def inject_reply(self, answer):
            pass

        async def destroy(self):
            BoomHandle.destroyed = True

    class BoomRunner(Runner):
        kind = "boom"

        async def provision(self, **kw):
            return BoomHandle()

    monkeypatch.setattr(routing_mod, "choose_runner",
                        lambda **kw: {"kind": "boom", "runner": BoomRunner(), "note": "test"})
    p = await new_project(ctx)
    agents = await ctx["svc"].projects.list_agents(p["id"])
    s = await ctx["svc"].sessions.request(project_id=p["id"], agent_id=agents[0]["id"])
    await ctx["svc"].sessions.start(s["id"])

    async def failed():
        return (await ctx["svc"].sessions.get(s["id"]))["status"] == "failed"
    await wait_for(failed, what="session failed")
    row = await ctx["svc"].sessions.get(s["id"])
    assert "runner exploded" in row["summary"] and BoomHandle.destroyed
    assert not os.path.exists(os.path.join(ctx["config"].work_dir, s["id"]))  # work dir destroyed


# --- Kiro runner process plumbing (fake kiro-cli, no credits) --------------

FAKE_KIRO = """#!{python}
import json, sys, pathlib
cfg = json.loads(pathlib.Path(".kiro/agents/agentos.json").read_text())
assert cfg["tools"] == ["@agentos"] and cfg["mcpServers"]["agentos"]["headers"]["Authorization"].startswith("Bearer ")
assert "--trust-tools=@agentos" in sys.argv and sys.argv[-1].startswith("## Current task")
print(json.dumps({{"type": "metadata", "data": {{"meteringUsage": [{{"value": 0.5, "unit": "credit"}}]}}}}))
print(json.dumps({{"type": "runFinished", "data": {{"status": "success", "finalText": "all done"}}}}))
"""


async def test_kiro_runner_end_to_end_with_fake_cli(tmp_path):
    from agentos.runners.kiro import KiroRunner
    fake = tmp_path / "kiro-cli"
    fake.write_text(FAKE_KIRO.format(python=sys.executable))
    fake.chmod(0o755)
    manifest = SessionManifest(**{**_manifest().model_dump(), "task": {
        "id": "t1", "name": "demo", "description": "d", "status": "todo", "approvalGate": False}})
    runner = KiroRunner(cli=str(fake), mcp_url="http://127.0.0.1:1/mcp", usd_per_credit=0.04)
    cwd = tmp_path / "work"
    cwd.mkdir()
    handle = await runner.provision(session_id="s1", manifest=manifest, runtime=_runtime(manifest), cwd=str(cwd))
    outcome = await asyncio.wait_for(handle.done, 10)
    assert outcome.status == "ok", outcome.error
    assert outcome.summary == "all done" and outcome.cost_usd == 0.02
    assert not mcp_http._sessions  # token revoked when the run ends
