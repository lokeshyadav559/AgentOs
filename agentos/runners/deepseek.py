"""
DeepSeek runner (BYOK, OpenAI-compatible API). Port of src/runners/deepseek.ts.
Uses httpx for async HTTP; tool calls loop mirrors the TS implementation.

Harness hardening (Fan et al., "An Empirical Study of Harness Design for
Coding Agents", arXiv:2609.20804): this is the one hand-rolled ReAct loop
in the codebase (the Claude cloud runner delegates its loop to the Agent
SDK, which manages this itself), so it is the one that needs it. Two
findings are applied, both to the fixed execution substrate rather than
as new agent-facing options:
- Stuck detection: a reminder after repeated identical tool calls, a hard
  stop after a longer identical-failing streak. The paper runs this in
  every condition it studies; cheap and uncontroversial.
- Context management, tier T1 (elision only): stale tool-result bodies
  are replaced with short stubs once the running transcript crosses a
  token-budget threshold, which is what prevents the unbounded
  `messages` list from blowing the context window on long tasks. See
  context_management.py for the tier-choice rationale.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from agentos.mcp.context import call_tool_logged, tool_index
from agentos.mcp.index import servers_for_manifest
from agentos.runners.base import Runner, RunnerHandle, SessionOutcome, build_prompts
from agentos.runners.models import estimate_deepseek_cost
from agentos.runners.context_management import elide_stale_tool_results
from agentos.runners.stuck_detection import StuckDetector

# Soft budget: elide stale tool results once the transcript crosses this
# many estimated tokens. 24k tokens leaves headroom under typical 32k-64k
# context windows for worker-tier models before the hard provider limit.
SOFT_CONTEXT_BUDGET_TOKENS = 24_000


class _DeepSeekHandle(RunnerHandle):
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


class DeepSeekRunner(Runner):
    """OpenAI-compatible chat-completions loop. Serves DeepSeek (BYOK) and,
    with kind="endpoint", any OpenAI-compatible gateway such as the
    Ericsson-provided LLM endpoint (no price table → cost not tracked)."""
    kind = "deepseek"

    def __init__(self, api_key: str, base_url: str = "https://api.deepseek.com", *,
                 kind: str = "deepseek", model: str | None = None) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self.kind = kind
        self._model = model  # overrides manifest.agent.model when set

    async def provision(self, *, session_id: str, manifest: Any, runtime: Any,
                        cwd: str, script: Any = None) -> _DeepSeekHandle:
        handle = _DeepSeekHandle()
        handle._runtime = runtime
        handle._task = asyncio.ensure_future(self._run(handle, session_id, manifest, runtime))
        return handle

    async def _run(self, handle: _DeepSeekHandle, session_id: str,
                    manifest: Any, runtime: Any) -> None:
        try:
            outcome = await self._invoke(session_id, manifest, runtime)
            if not handle._done_fut.done():
                handle._done_fut.set_result(outcome)
        except Exception as e:
            if not handle._done_fut.done():
                handle._done_fut.set_result(SessionOutcome(
                    status="failed", summary=None, cost_usd=None,
                    commit_shas=[], error=str(e),
                ))

    async def _invoke(self, session_id: str, manifest: Any, runtime: Any) -> SessionOutcome:
        tools = tool_index(servers_for_manifest(manifest.mcpConnections))
        tools_schema = [
            {"type": "function", "function": {
                "name": name, "description": tool.description, "parameters": tool.input_schema,
            }}
            for name, (_, tool) in tools.items()
        ]
        model = self._model or manifest.agent.model
        system, user_msg = build_prompts(manifest)

        messages = [{"role": "user", "content": user_msg}]
        total_prompt_tokens = total_completion_tokens = 0
        stuck = StuckDetector()

        async with httpx.AsyncClient(timeout=120) as client:
            for _ in range(50):  # max tool-call rounds
                elided = elide_stale_tool_results(messages, soft_budget_tokens=SOFT_CONTEXT_BUDGET_TOKENS)
                if elided is not messages:
                    messages[:] = elided
                payload = {
                    "model": model,
                    "messages": [{"role": "system", "content": system}, *messages],
                    "max_tokens": 4096,
                }
                if tools_schema:  # some gateways reject "tools": null
                    payload |= {"tools": tools_schema, "tool_choice": "auto"}
                resp = await client.post(
                    f"{self._base_url}/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self._api_key}",
                              "Content-Type": "application/json"},
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()

                usage = data.get("usage", {})
                total_prompt_tokens += usage.get("prompt_tokens", 0)
                total_completion_tokens += usage.get("completion_tokens", 0)

                choice = data["choices"][0]
                msg = choice["message"]
                messages.append(msg)

                if choice["finish_reason"] == "tool_calls":
                    for tc in msg.get("tool_calls", []):
                        fn = tc["function"]
                        try:
                            args = json.loads(fn.get("arguments") or "{}")
                        except json.JSONDecodeError:
                            args = {}
                        entry = tools.get(fn["name"])
                        if entry:
                            tool_output, tool_error = await call_tool_logged(
                                runtime, entry[0], entry[1].name, args)
                        else:
                            tool_output, tool_error = None, f"unknown tool {fn['name']}"

                        stuck_result = stuck.record(fn["name"], args, tool_error is not None)
                        if stuck_result.should_stop:
                            return SessionOutcome(
                                status="failed", summary=None, cost_usd=None, commit_shas=[],
                                error=f"stuck: repeated identical failing call to {fn['name']}",
                            )

                        tool_content = json.dumps(tool_output) if tool_output is not None else (tool_error or "")
                        if stuck_result.reminder:
                            tool_content = f"{tool_content}\n\n{stuck_result.reminder}"
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": tool_content,
                        })
                    continue

                # finish_reason == "stop" or other
                summary = msg.get("content") or ""
                cost = (estimate_deepseek_cost(model, total_prompt_tokens, total_completion_tokens)
                        if self.kind == "deepseek" else None)
                return SessionOutcome(status="ok", summary=summary[:500], cost_usd=cost, commit_shas=[])

        return SessionOutcome(status="failed", summary=None, cost_usd=None,
                               commit_shas=[], error="max tool-call rounds exceeded")
