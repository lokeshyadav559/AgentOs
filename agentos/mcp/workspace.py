"""
Workspace MCP: file access to the repos cloned into this session's work dir.

Granted automatically when the session has repo grants. Paths are virtual,
"/<mountPath>/<file>". `git-read` mounts are read-only and `git-write`
mounts are writable; nothing outside a mount (or inside .git) is reachable.
Changes in git-write mounts are committed and pushed at teardown.
"""
from __future__ import annotations

from pathlib import Path

from agentos.mcp.context import STR, McpServer, McpTool, create_mcp_server, schema

MAX_READ_BYTES = 512 * 1024


def _resolve(rt, path: str, write: bool) -> Path:
    for m in getattr(rt, "mounts", []):
        mount = "/" + m["mountPath"].strip("/")
        if path == mount or path.startswith(mount + "/"):
            root = Path(m["dir"]).resolve()
            target = (root / path[len(mount):].lstrip("/")).resolve()
            if not target.is_relative_to(root):
                raise PermissionError(f"workspace path escapes its mount: {path}")
            if ".git" in target.relative_to(root).parts:
                raise PermissionError("the .git directory is managed by AgentOS")
            if write and m["permissions"] != "git-write":
                raise PermissionError(f"{mount} is mounted read-only (git-read)")
            return target
    mounts = ", ".join("/" + m["mountPath"].strip("/") for m in getattr(rt, "mounts", [])) or "(none)"
    raise PermissionError(f"{path} is not inside a granted repo mount ({mounts})")


def create_workspace_mcp_server() -> McpServer:
    async def ws_list(rt, args):
        path = args.get("path") or "/"
        if path == "/":
            return {"entries": [{"path": "/" + m["mountPath"].strip("/"), "type": "dir",
                                 "permissions": m["permissions"]} for m in getattr(rt, "mounts", [])]}
        target = _resolve(rt, path, write=False)
        if not target.is_dir():
            raise FileNotFoundError(f"not a directory: {path}")
        base = path.rstrip("/")
        return {"entries": sorted(
            ({"path": f"{base}/{p.name}", "type": "dir" if p.is_dir() else "file"}
             for p in target.iterdir() if p.name != ".git"), key=lambda e: e["path"])}

    async def ws_read(rt, args):
        target = _resolve(rt, args["path"], write=False)
        if not target.is_file():
            raise FileNotFoundError(f"file not found: {args['path']}")
        data = target.read_bytes()
        return {"path": args["path"], "size": len(data), "truncated": len(data) > MAX_READ_BYTES,
                "content": data[:MAX_READ_BYTES].decode(errors="replace")}

    async def ws_write(rt, args):
        target = _resolve(rt, args["path"], write=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args["content"])
        return {"ok": True, "path": args["path"], "size": target.stat().st_size}

    async def ws_delete(rt, args):
        target = _resolve(rt, args["path"], write=True)
        if not target.is_file():
            raise FileNotFoundError(f"file not found: {args['path']}")
        target.unlink()
        return {"ok": True}

    return create_mcp_server("workspace", [
        McpTool("workspace.list", "List repo mounts (path '/') or a folder inside one.", ws_list,
                schema(path=STR)),
        McpTool("workspace.read", "Read a text file from a cloned repo.", ws_read, schema(("path",), path=STR)),
        McpTool("workspace.write", "Create or replace a text file in a git-write repo mount.", ws_write,
                schema(("path", "content"), path=STR, content=STR)),
        McpTool("workspace.delete", "Delete a file in a git-write repo mount.", ws_delete,
                schema(("path",), path=STR)),
    ])
