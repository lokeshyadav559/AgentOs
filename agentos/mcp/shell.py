"""
The shell tool server: run commands in the session's throwaway sandbox.

Granted per agent (the "shell" connection). The sandbox starts empty at
/workspace (scratch space), with each granted repo at its mount path —
read-only for git-read. Everything is deleted when the session ends, except
changes in git-write repos, which AgentOS commits and pushes.
"""
from __future__ import annotations

from agentos.mcp.context import STR, McpServer, McpTool, create_mcp_server, schema


def create_shell_mcp_server() -> McpServer:
    async def run(rt, args):
        sandbox = getattr(rt, "sandbox", None)
        if sandbox is None:
            raise PermissionError("no sandbox for this session (shell is unavailable)")
        limit = rt.services.config.sandbox_timeout
        timeout = min(int(args.get("timeoutSeconds") or limit), limit)
        return await sandbox.run(args["command"], timeout)

    return create_mcp_server("shell", [
        McpTool("shell.run",
                "Run a shell command (sh -c) in this session's sandbox. Working dir /workspace (scratch); "
                "granted repos are at their mount paths. Network only if the manifest allows it. "
                "Returns exitCode, stdout, stderr (long output keeps the tail).",
                run, schema(("command",), command=STR,
                            timeoutSeconds={"type": "integer", "description": "default and max: the server limit"})),
    ])
