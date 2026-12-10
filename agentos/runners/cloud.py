"""
Cloud runner (Claude Agent SDK via Strands Agents). Port of src/runners/cloud.ts.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

from agentos.mcp.context import call_tool_logged, tool_index
from agentos.mcp.index import servers_for_manifest
from agentos.runners.base import Runner, RunnerHandle, SessionOutcome, build_prompts


class _CloudHandle(RunnerHandle):
    def __init__(self) -> None:
        self._done_fut: asyncio.Future[SessionOutcome] = asyncio.get_event_loop().create_future()
        self._runtime: Any = None
        self._task: asyncio.Future | None = None

    @property
    def done(self):
        return self._done_fut

    async def inject_reply(self, answer: dict) -> None:
        if self._runtime:
            self._runtime.inject_answer(answer)

    async def destroy(self) -> None:
        if self._runtime:
            self._runtime.cancel_wait()
        if self._task and not self._task.done():
            self._task.cancel()  # stop the model loop, not just the inbox wait


class CloudClaudeRunner(Runner):
    """
    Runs agent sessions via the Anthropic Strands Agents SDK.
    The MCP servers are exposed as in-process tools through a custom tool adapter.
    """
    kind = "cloud"

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    async def provision(self, *, session_id: str, manifest: Any, runtime: Any,
                        cwd: str, script: Any = None) -> _CloudHandle:
        handle = _CloudHandle()
        handle._runtime = runtime
        handle._task = asyncio.ensure_future(self._run(handle, session_id, manifest, runtime, cwd))
        return handle

    async def _run(self, handle: _CloudHandle, session_id: str, manifest: Any,
                    runtime: Any, cwd: str) -> None:
        try:
            outcome = await self._invoke_agent(session_id, manifest, runtime, cwd)
            if not handle._done_fut.done():
                handle._done_fut.set_result(outcome)
        except Exception as e:
            if not handle._done_fut.done():
                handle._done_fut.set_result(SessionOutcome(
                    status="failed", summary=None, cost_usd=None,
                    commit_shas=[], error=str(e),
                ))

    async def _invoke_agent(self, session_id: str, manifest: Any, runtime: Any, cwd: str) -> SessionOutcome:
        from strands import Agent  # type: ignore[import-untyped]
        from strands.models.anthropic import AnthropicModel  # type: ignore[import-untyped]

        tools = [_strands_tool(name, server, tool, runtime)
                 for name, (server, tool) in tool_index(servers_for_manifest(manifest.mcpConnections)).items()]
        system_prompt, task_prompt = build_prompts(manifest)

        agent = Agent(
            # A bare model string would make Strands default to Bedrock; pin Anthropic + this key.
            model=AnthropicModel(client_args={"api_key": self._api_key},
                                 model_id=manifest.agent.model, max_tokens=8192),
            system_prompt=system_prompt,
            tools=tools,
            callback_handler=None,  # default handler prints the transcript to stdout
        )
        # Async end to end: tools run on this event loop, next to McpRuntime's DB session.
        result = await agent.invoke_async(task_prompt)

        usage = result.metrics.accumulated_usage
        cost = round((usage.get("inputTokens", 0) * 15 + usage.get("outputTokens", 0) * 75)
                     / 1_000_000, 6)  # claude-opus-4 list price approximation

        return SessionOutcome(
            status="ok",
            summary=str(result)[:500] if result else "done",
            cost_usd=cost,
            commit_shas=[],
        )


def _strands_tool(name: str, server, mcp_tool, runtime):
    """Expose one ACL'd AgentOS tool to Strands with its real input schema."""
    from strands.tools.tools import PythonAgentTool  # type: ignore[import-untyped]

    async def run(tool_use, **_):
        output, error = await call_tool_logged(runtime, server, mcp_tool.name, tool_use.get("input"))
        return {"toolUseId": tool_use["toolUseId"], "status": "error" if error else "success",
                "content": [{"text": error if error else json.dumps(output)}]}

    spec = {"name": name, "description": mcp_tool.description,
            "inputSchema": {"json": mcp_tool.input_schema}}
    return PythonAgentTool(name, spec, run)
