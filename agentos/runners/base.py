"""
Runner interface and the prompt builder every runner shares.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


class RunnerUnavailableError(Exception):
    """
    Raised by choose_runner() when no real runner can be provisioned for a
    session (missing API key, or an unimplemented runner kind). There is no
    silent fallback — a session that cannot get a real runner must fail
    loudly rather than appear to succeed.
    """


@dataclass
class SessionOutcome:
    status: str  # "ok" | "failed"
    summary: str | None
    cost_usd: float | None
    commit_shas: list[str] = field(default_factory=list)
    error: str | None = None


class RunnerHandle(ABC):
    @property
    @abstractmethod
    def done(self):
        """Awaitable that resolves to SessionOutcome."""
        ...

    @abstractmethod
    async def inject_reply(self, answer: dict) -> None: ...

    @abstractmethod
    async def destroy(self) -> None: ...


class Runner(ABC):
    kind: str

    @abstractmethod
    async def provision(self, *, session_id: str, manifest: Any,
                        runtime: Any, cwd: str, script: Any = None) -> RunnerHandle: ...


def _v(x: Any) -> Any:
    return getattr(x, "value", x)  # enum or plain string


def build_prompts(manifest: Any) -> tuple[str, str]:
    """(system prompt, first user message): foundational + role prompt + skills
    + the session manifest, then the task or goal as the opening message."""
    m = manifest
    system = [m.agent.foundationalPrompt, "", "## Your role", m.agent.rolePrompt]
    skill_text = "\n\n".join(f"### /{s.get('slug')}\n{s['body']}" for s in m.agent.skills if s.get("body"))
    if skill_text:
        system += ["", "## Skills", skill_text]
    env = m.environment
    system += [
        "", "## Session manifest (runtime inputs)",
        f"- Agent: {m.agent.name} ({m.agent.title})",
        f"- Model: {m.agent.model}",
        f"- MCP connections: {', '.join(m.mcpConnections) or '(none)'}",
        f"- Skills: {', '.join('/' + str(s.get('slug')) for s in m.agent.skills) or '(none)'}",
        "- Filesystem grants: " + ("; ".join(
            f"{g.folderPath} (read={g.canRead}, write={g.canWrite}, delete={g.canDelete})"
            for g in m.filesystemGrants) or "(none)"),
        f"- Repos: {', '.join(f'{r.mountPath} ({_v(r.permissions)})' for r in m.repos) or '(none)'}",
        "- Shell: " + ((f"yes — sandbox at /workspace, network "
                        f"{'on' if env and _v(env.networking) == 'open' else 'off'}")
                       if "shell" in m.mcpConnections else "no"),
        "- Network: " + ("open (internet allowed)" if env and _v(env.networking) == "open" else
                         f"limited → only {', '.join(env.allowedHosts)}" if env and env.allowedHosts else
                         "none"),
        f"- Collaboration list: {', '.join(m.collaborationList) or '(none)'}",
        "- Inbox access: " + ("yes (use it only when stuck or a decision is needed)" if m.inboxAccess else "no"),
        f"- Env vars: {', '.join(m.envNames) or '(none)'}",
    ]

    user: list[str] = []
    if m.task:
        user += [
            "## Current task", f"# {m.task.name}", m.task.description,
            f"Status: {_v(m.task.status)}",
            "Approval gate: " + ("YES — never mark this task done; leave it in review and inbox the human"
                                 if m.task.approvalGate else "no"),
            f"Attachments: {', '.join(a.get('path', '') for a in m.task.attachments) or '(none)'}",
        ]
    if m.goal:
        user += [
            "" if user else None, "## Goal context", f"# {m.goal.title}", m.goal.spec, "",
            "Definition of done (checkboxes):", *[f"- [ ] {d}" for d in m.goal.definitionOfDone], "",
            "Progress log so far:", m.goal.progressLog or "(empty)",
        ]
    return "\n".join(system), "\n".join(x for x in user if x is not None)
