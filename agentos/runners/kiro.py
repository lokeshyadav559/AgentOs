"""
Kiro runner — drives a local `kiro-cli chat` in headless mode, billed to the
developer's own Kiro subscription instead of an API key.

Per session it writes a Kiro agent config into the session work dir whose
only tools are the AgentOS MCP servers, served over HTTP by this process
(agentos/mcp/http.py) behind a per-session bearer token. Kiro's built-in
tools (shell, file write, sub-agents) are not granted, so the AgentOS ACLs
remain the only path to side effects. Output is read as `stream-json`
(ACP events as JSON Lines).
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from agentos.mcp import http as mcp_http
from agentos.mcp.index import servers_for_manifest
from agentos.runners.base import Runner, RunnerHandle, SessionOutcome, build_prompts

AGENT_NAME = "agentos"
# inbox.ask blocks its tool call until a human replies; let that take a day.
MCP_TOOL_TIMEOUT_MS = 24 * 60 * 60 * 1000


class _KiroHandle(RunnerHandle):
    def __init__(self, runtime: Any) -> None:
        self._done_fut: asyncio.Future[SessionOutcome] = asyncio.get_event_loop().create_future()
        self._runtime = runtime
        self._proc: asyncio.subprocess.Process | None = None
        self._destroyed = False

    @property
    def done(self):
        return self._done_fut

    async def inject_reply(self, answer: dict) -> None:
        self._runtime.inject_answer(answer)

    async def destroy(self) -> None:
        self._destroyed = True
        self._runtime.cancel_wait()
        if self._proc and self._proc.returncode is None:
            self._proc.kill()


def agent_config(system_prompt: str, mcp_url: str, token: str) -> dict:
    return {
        "name": AGENT_NAME,
        "description": "AgentOS session (generated; do not edit)",
        "prompt": system_prompt,
        "mcpServers": {
            "agentos": {
                "url": mcp_url,
                "headers": {"Authorization": f"Bearer {token}"},
                "timeout": MCP_TOOL_TIMEOUT_MS,
            },
        },
        "tools": ["@agentos"],
        "allowedTools": ["@agentos"],
    }


def parse_stream(lines: list[str]) -> tuple[dict | None, float]:
    """Return (runFinished data, credits used) from stream-json lines."""
    finished, credits = None, 0.0
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "metadata":
            credits += sum(u.get("value", 0) for u in ev["data"].get("meteringUsage", [])
                           if u.get("unit") == "credit")
        elif ev.get("type") == "runFinished":
            finished = ev["data"]
    return finished, credits


class KiroRunner(Runner):
    kind = "kiro"

    def __init__(self, *, cli: str, mcp_url: str, model: str | None = None,
                 usd_per_credit: float | None = None, kind: str = "kiro") -> None:
        self._cli = cli
        self._mcp_url = mcp_url
        self._model = model
        self._usd_per_credit = usd_per_credit
        self.kind = kind  # "kiro" (LLM backend) or "local" (the §16 local runner)

    async def provision(self, *, session_id: str, manifest: Any, runtime: Any,
                        cwd: str, script: Any = None) -> _KiroHandle:
        handle = _KiroHandle(runtime)
        token = mcp_http.register(runtime, servers_for_manifest(manifest.mcpConnections))
        system, prompt = build_prompts(manifest)

        cfg_path = Path(cwd) / ".kiro" / "agents" / f"{AGENT_NAME}.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(agent_config(system, self._mcp_url, token), indent=2))
        os.chmod(cfg_path, 0o600)  # holds the session token

        args = [self._cli, "chat", "--no-interactive", "--agent", AGENT_NAME,
                "--output-format", "stream-json", "--require-mcp-startup",
                "--trust-tools=@agentos"]  # trust only AgentOS tools, never built-ins
        if self._model:
            args += ["--model", self._model]
        args.append(prompt or "Begin your work.")

        try:
            stderr = open(Path(cwd) / "kiro-stderr.log", "wb")
            handle._proc = await asyncio.create_subprocess_exec(
                *args, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=stderr,
                limit=16 * 1024 * 1024,  # single ACP events can be large
            )
        except Exception:
            mcp_http.unregister(token)
            raise
        asyncio.ensure_future(self._run(handle, token, stderr, Path(cwd)))
        return handle

    async def _run(self, handle: _KiroHandle, token: str, stderr, cwd: Path) -> None:
        try:
            outcome = await self._collect(handle, token, stderr, cwd)
        except Exception as e:  # never leave the session hanging in "running"
            outcome = SessionOutcome("failed", None, None, [], f"kiro runner error: {e}")
        if not handle._done_fut.done():
            handle._done_fut.set_result(outcome)

    async def _collect(self, handle: _KiroHandle, token: str, stderr, cwd: Path) -> SessionOutcome:
        proc = handle._proc
        lines: list[str] = []
        try:
            async for raw in proc.stdout:
                # Keep only the events parse_stream reads; chunks/tool events are dropped.
                if b'"runFinished"' in raw or b'"metadata"' in raw:
                    lines.append(raw.decode(errors="replace"))
            rc = await proc.wait()
        finally:
            mcp_http.unregister(token)
            stderr.close()

        finished, credits = parse_stream(lines)
        cost = round(credits * self._usd_per_credit, 6) if self._usd_per_credit is not None else None
        if handle._destroyed:
            return SessionOutcome("failed", None, cost, [], "session destroyed")
        if rc == 0 and finished and finished.get("status") == "success":
            return SessionOutcome("ok", (finished.get("finalText") or "done")[:500], cost, [])
        try:  # the work dir may already be torn down after a cancel
            tail = (cwd / "kiro-stderr.log").read_text(errors="replace")[-500:].strip()
        except OSError:
            tail = ""
        reason = (finished or {}).get("status") or f"exit code {rc}"
        return SessionOutcome("failed", None, cost, [], f"kiro-cli {reason}: {tail}".rstrip(": "))
