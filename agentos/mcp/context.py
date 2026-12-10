"""
MCP runtime context. Port of src/mcp/context.ts.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

MAX_REPORT_CHARS = 20_000  # per collaborator report handed back to the parent


class McpRuntime:
    def __init__(self, *, session_id: str, manifest: Any, services: Any,
                 on_tool_call: Callable, on_status: Callable,
                 mounts: Optional[list[dict]] = None) -> None:
        self.session_id = session_id
        self.manifest = manifest
        self.services = services
        self.mounts = mounts or []  # cloned repos: {mountPath, permissions, dir}
        self._on_tool_call = on_tool_call
        self._on_status = on_status
        self._answer: Optional[dict] = None
        self._answer_event: asyncio.Event = asyncio.Event()
        self._cancelled = False
        self.spawned: set[str] = set()  # collaborator task ids this session created

    async def record_tool_call(self, entry: dict) -> None:
        await self._on_tool_call(self.session_id, entry)

    async def _tell_human(self, verb: str, push_title: str, message: dict) -> None:
        m = self.manifest
        text = (message.get("body") or "")[:120]
        await self.services.activity.emit(
            project_id=m.projectId, type="inbox", actor=m.agent.name,
            message=f"{verb} the human: {text}", session_id=self.session_id,
            task_id=m.task.id if m.task else None, goal_id=m.goal.id if m.goal else None,
        )
        try:
            await self.services.push.notify(push_title, f"{m.agent.name}: {text}", "/inbox")
        except Exception:
            pass  # a push outage must never break the session

    async def on_inbox_question(self, message: dict) -> None:
        await self._on_status(self.session_id, "waiting-inbox")
        await self._tell_human("asked", "AgentOS needs you", message)

    async def on_inbox_note(self, message: dict) -> None:
        await self._tell_human("messaged", "AgentOS message", message)  # session keeps running

    async def spawn_collaborator(self, agent_name: str, brief: str) -> dict:
        list_ = self.manifest.collaborationList
        if agent_name not in list_:
            raise ValueError(f'collaborator "{agent_name}" not on list [{", ".join(list_)}]')
        from agentos.db.models import Agent as AgentRow
        from agentos.db.client import get_session as _get_session
        from sqlalchemy import select, and_
        async with _get_session() as db:
            result = await db.execute(
                select(AgentRow).where(
                    and_(AgentRow.project_id == self.manifest.projectId,
                         AgentRow.name == agent_name)
                )
            )
            agent = result.scalar_one_or_none()
        if not agent:
            raise ValueError(f'unknown agent "{agent_name}"')
        task = await self.services.tasks.spawn_collaborator(
            project_id=self.manifest.projectId,
            agent_id=agent.id,
            agent_name=agent_name,
            brief=brief,
            parent_task_id=self.manifest.task.id if self.manifest.task else None,
            parent_session_id=self.session_id,
        )
        self.spawned.add(task["id"])
        return task

    async def wait_for_collaborator(self, task_id: str, poll_s: float = 2.0) -> dict:
        """Block until a subtask this session spawned has finished, then hand back
        what it produced (status, summary, attached report text). The parent gets
        only the child's output for its own brief — no extra filesystem access.
        ponytail: DB polling every poll_s; an event bus would avoid it if many
        sessions wait at once."""
        if task_id not in self.spawned:
            raise PermissionError("can only wait for collaborators this session spawned")
        while True:
            if self._cancelled:
                raise PermissionError("session was cancelled")
            task = await self.services.tasks.get(task_id)
            last = await self.services.sessions.last_for_task(task_id)
            ended = last and last["status"] in ("destroyed", "failed")
            not_started = task and not last and any(
                a.get("message", "").startswith("not started:") for a in task.get("activity", []))
            if task and (task["status"] in ("done", "review") or ended or not_started):
                break
            await asyncio.sleep(poll_s)
        reports = []
        for fid in task.get("attachmentIds", []):
            f = await self.services.files.get_by_id(fid)
            if not f:
                continue
            _, content = await self.services.files.read(self.manifest.projectId, f["path"])
            reports.append({"path": f["path"], "content": content.decode("utf-8", "replace")[:MAX_REPORT_CHARS]})
        return {"taskId": task_id, "status": task["status"],
                "sessionStatus": last["status"] if last else "not-started",
                "summary": (last or {}).get("summary") or (task["activity"][-1]["message"] if not last else None),
                "reports": reports}

    def answer(self) -> Optional[dict]:
        return self._answer

    def expect_answer(self) -> None:
        """Drop any stale reply; call before posting a question."""
        self._answer = None
        self._answer_event.clear()

    async def wait_for_answer(self) -> Optional[dict]:
        # No clear() here: a reply that lands between posting the question
        # and this await must not be lost (expect_answer() resets instead).
        await self._answer_event.wait()
        self._answer_event.clear()
        answer, self._answer = self._answer, None
        if self._cancelled:
            return None
        return answer

    async def on_inbox_answered(self) -> None:
        await self._on_status(self.session_id, "running")

    def inject_answer(self, answer: dict) -> None:
        self._answer = answer
        self._answer_event.set()

    def cancel_wait(self) -> None:
        self._cancelled = True
        self._answer_event.set()


class McpServer:
    def __init__(self, name: str, tools: list["McpTool"], network_hosts: list[str] = None) -> None:
        self.name = name
        self.tools = tools
        self.network_hosts = network_hosts or []
        self._by_name = {t.name: t for t in tools}

    async def call(self, rt: McpRuntime, tool_name: str, args: Any) -> Any:
        tool = self._by_name.get(tool_name)
        if not tool:
            raise ValueError(f"unknown tool {self.name}.{tool_name}")
        if rt._cancelled:
            raise PermissionError("session was cancelled")
        # Network wall
        from agentos.acl.grants import network_allowed
        for host in self.network_hosts:
            if not network_allowed(rt.manifest.environment, host):
                raise PermissionError(
                    f"network wall denied: {self.name} ({host}) not in environment allowlist"
                )
        return await tool.handler(rt, args or {})

    def list_tools(self) -> list[dict]:
        return [{"name": t.name, "description": t.description} for t in self.tools]


def schema(required: tuple[str, ...] = (), **props: dict) -> dict:
    """Compact JSON-Schema object builder for tool inputs."""
    return {"type": "object", "properties": props, "required": list(required)}


STR = {"type": "string"}


class McpTool:
    def __init__(self, name: str, description: str, handler: Callable,
                 input_schema: Optional[dict] = None) -> None:
        self.name = name
        self.description = description
        self.handler = handler
        self.input_schema = input_schema or schema()


def tool_index(servers: list[McpServer]) -> dict[str, tuple[McpServer, McpTool]]:
    """Wire-safe tool names (dots → underscores, as model APIs and MCP
    clients require) mapped back to their server and tool."""
    return {t.name.replace(".", "_"): (s, t) for s in servers for t in s.tools}


async def call_tool_logged(rt: McpRuntime, server: McpServer, tool_name: str,
                           args: Any) -> tuple[Any, Optional[str]]:
    """Call a tool through the ACL'd server and append it to the session's
    tool-call log. Returns (output, error)."""
    from datetime import datetime, timezone
    ts = datetime.now(timezone.utc).isoformat()
    output, error = None, None
    try:
        output = await server.call(rt, tool_name, args or {})
    except Exception as e:
        error = str(e)
    await rt.record_tool_call({"ts": ts, "name": tool_name, "input": args or {},
                               "output": output, "error": error})
    return output, error


def create_mcp_server(name: str, tools: list[McpTool], network_hosts: list[str] = None) -> McpServer:
    return McpServer(name, tools, network_hosts or [])
