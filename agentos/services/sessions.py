from __future__ import annotations
"""
Sessions: the lifecycle of one throwaway agent run.

request -> start: manifest -> runner routing -> fresh work dir + repo clones
-> provision -> outcome -> commit + push git-write mounts -> destroy (runner
handle + work dir) -> follow-ups (goal loop, push). Also hosts the inbox
resume path, cancel, restart recovery and the live (SSE) event fan-out.
"""
import asyncio
import os
import re
import shutil
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import or_, select

from agentos.db.client import get_session
from agentos.db.models import Agent as AgentRow, Session as SessionRow

ACTIVE_STATUSES = ("requested", "starting", "running", "waiting-inbox", "committing")
TOOL_LOG_CAP = 2000
GOAL_LOOP_EXCLUDED = ("customer-support", "linkedin-content")  # not goal specialists


from agentos.errors import HttpError  # noqa: E402  (re-exported)


def redact_url_credentials(text: str, credential: str | None = None) -> str:
    """Mask a repo credential (and any https userinfo) before text is persisted:
    git echoes the clone URL, which carries the injected credential."""
    if credential:
        text = text.replace(credential, "***")
    return re.sub(r"(https?://)[^@\s/]+@", r"\1***@", text)


async def _git(*args: str, cwd: str | None = None, timeout: float = 120) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"git {args[0]} timed out after {timeout:.0f}s")
    if proc.returncode:
        raise RuntimeError((err or out).decode(errors="replace").strip() or f"git {args[0]} failed")
    return out.decode(errors="replace").strip()


class SessionService:
    def __init__(self, config: Any, services: Any) -> None:
        self._config = config
        self._svc = services
        self._handles: dict[str, dict] = {}       # sessionId → {handle, taskId, cancel}
        self._active: set[str] = set()            # sessions between start() and teardown
        self._active_tasks: set[str] = set()      # tasks with a session in flight
        self._subscribers: dict[str, list[Callable]] = defaultdict(list)

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    async def get(self, session_id: str) -> dict | None:
        async with get_session() as db:
            result = await db.execute(select(SessionRow).where(SessionRow.id == session_id))
            row = result.scalar_one_or_none()
        return _row_to_dict(row) if row else None

    async def list(self, project_id: str | None = None) -> list[dict]:
        async with get_session() as db:
            q = select(SessionRow)
            if project_id:
                q = q.where(SessionRow.project_id == project_id)
            result = await db.execute(q.order_by(SessionRow.started_at.desc()))
            return [_row_to_dict(r) for r in result.scalars().all()]

    async def last_for_task(self, task_id: str) -> dict | None:
        async with get_session() as db:
            result = await db.execute(select(SessionRow).where(SessionRow.task_id == task_id)
                                      .order_by(SessionRow.started_at.desc()).limit(1))
            row = result.scalar_one_or_none()
        return _row_to_dict(row) if row else None

    def is_task_running(self, task_id: str) -> bool:
        return task_id in self._active_tasks

    def _choose_runner(self, agent: Any, goal_preference: str | None = None) -> dict:
        from agentos.runners.routing import choose_runner  # looked up per call (tests patch it)
        c = self._config
        scheduler = getattr(self._svc, "scheduler", None)
        return choose_runner(
            agent_preference=agent.runner_preference,
            goal_preference=goal_preference,
            cloud_busy=scheduler.is_cloud_busy() if scheduler else False,
            model=agent.model,
            anthropic_api_key=c.anthropic_api_key,
            deepseek_api_key=c.deepseek_api_key,
            deepseek_base_url=c.deepseek_base_url,
            backend=c.llm_backend,
            endpoint_url=c.llm_endpoint_url,
            endpoint_api_key=c.llm_endpoint_api_key,
            endpoint_model=c.llm_endpoint_model,
            kiro_cli=c.kiro_cli,
            kiro_model=c.kiro_model,
            kiro_usd_per_credit=c.kiro_usd_per_credit,
            public_url=c.public_url,
            local_enabled=c.local_runner_enabled,
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def request(self, *, project_id: str, agent_id: str,
                      task_id: str | None = None, goal_id: str | None = None) -> dict:
        """Create a session row in 'requested' state (fails fast if no runner).
        A task gets at most one session in flight: the claim is taken here, before
        any await, so a scheduler dispatch racing a manual run gets a 409."""
        if task_id:
            if task_id in self._active_tasks:
                raise HttpError(409, "task already has a session in flight")
            self._active_tasks.add(task_id)  # start()/_release() own the claim from here
        try:
            return await self._request(project_id, agent_id, task_id, goal_id)
        except BaseException:
            if task_id:
                self._active_tasks.discard(task_id)
            raise

    async def _request(self, project_id: str, agent_id: str,
                       task_id: str | None, goal_id: str | None) -> dict:
        from agentos.db.models import Goal as GoalRow, Task as TaskRow
        from agentos.runners.base import RunnerUnavailableError
        async with get_session() as db:
            agent = (await db.execute(select(AgentRow).where(AgentRow.id == agent_id))).scalar_one_or_none()
            task = (await db.execute(select(TaskRow).where(TaskRow.id == task_id))).scalar_one_or_none() \
                if task_id else None
            goal = (await db.execute(select(GoalRow).where(GoalRow.id == goal_id))).scalar_one_or_none() \
                if goal_id else None
        if not agent:
            raise HttpError(404, "agent not found")
        if task_id:
            if not task:
                raise HttpError(404, "task not found")
            if task.assignee_agent_id and task.assignee_agent_id != agent.id:
                raise HttpError(403, "task is assigned to another agent")
        if goal_id:
            if not goal:
                raise HttpError(404, "goal not found")
            if not goal.dod_approved:
                raise HttpError(409, "goal definition of done is not approved yet")

        try:
            choice = self._choose_runner(agent, goal.runner_preference if goal else None)
        except RunnerUnavailableError as e:
            raise HttpError(400, str(e)) from e
        row = SessionRow(
            id=str(uuid.uuid4()), project_id=project_id, agent_id=agent_id,
            task_id=task_id, goal_id=goal_id, runner=choice["kind"], status="requested",
            tool_call_log=[], started_at=datetime.now(timezone.utc).isoformat(), commit_shas=[],
        )
        async with get_session() as db:
            db.add(row)
            await db.commit()
        if task_id:
            await self._svc.tasks.add_session(task_id, row.id)
        if goal_id:
            await self._svc.goals.add_session(goal_id, row.id)
        return _row_to_dict(row)

    async def start(self, session_id: str) -> None:
        """Provision and launch a requested session; teardown runs in _await_done."""
        if session_id in self._active:
            raise HttpError(409, "session already active")
        s = await self.get(session_id)
        if not s or s["status"] != "requested":
            if s and s["taskId"]:
                self._active_tasks.discard(s["taskId"])  # drop request()'s claim
            if not s:
                raise HttpError(404, "session not found")
            raise HttpError(409, f"session is {s['status']}")
        self._active.add(session_id)
        if s["taskId"]:
            self._active_tasks.add(s["taskId"])
        try:
            await self._launch(session_id)
        except BaseException:
            self._release(session_id, s["taskId"])
            raise

    def _release(self, session_id: str, task_id: str | None) -> None:
        self._active.discard(session_id)
        if task_id:
            self._active_tasks.discard(task_id)

    def _work_dir(self, session_id: str) -> str:
        return os.path.join(self._config.work_dir, session_id)

    def _remove_dirs(self, session_id: str) -> None:
        """Work dir plus its siblings: sandbox scratch (+ bwrap /tmp) and the git store."""
        base = self._work_dir(session_id)
        for d in (base, base + ".scratch", base + ".scratch.tmp", base + ".git-store"):
            shutil.rmtree(d, ignore_errors=True)

    async def _launch(self, session_id: str) -> None:
        from agentos.acl.grants import build_session_manifest
        from agentos.db.models import (
            Environment as EnvironmentRow, File as FileRow, Goal as GoalRow,
            McpConnection as McpConnectionRow, Skill as SkillRow, Task as TaskRow,
        )
        from agentos.domain.types import SessionManifest
        from agentos.mcp.context import McpRuntime
        from agentos.mcp.index import known_server_names
        from agentos.runners.base import RunnerUnavailableError

        async with get_session() as db:
            row = (await db.execute(select(SessionRow).where(SessionRow.id == session_id))).scalar_one()
            agent = (await db.execute(select(AgentRow).where(AgentRow.id == row.agent_id))).scalar_one_or_none()
            if not agent:
                raise HttpError(404, "session agent not found")
            pid = row.project_id

            # Skills resolve by id OR slug (seeded projects store ids, YAML-pushed ones slugs),
            # in declared order.
            keys = agent.skill_ids or []
            found = (await db.execute(select(SkillRow).where(
                SkillRow.project_id == pid, or_(SkillRow.id.in_(keys), SkillRow.slug.in_(keys))))).scalars().all()
            by_key = {k: s for s in found for k in (s.id, s.slug)}
            skills = list({id(s): s for s in (by_key[k] for k in keys if k in by_key)}.values())

            # MCP connections: ids map to names; plain names pass through. Only known servers.
            conns = (await db.execute(select(McpConnectionRow).where(McpConnectionRow.project_id == pid))).scalars()
            name_by_id = {c.id: c.name for c in conns}
            known = known_server_names()
            mcp_names = [n for n in (name_by_id.get(k, k) for k in agent.mcp_connection_ids or []) if n in known]

            env = (await db.execute(select(EnvironmentRow).where(EnvironmentRow.id == agent.environment_id))
                   ).scalar_one_or_none() if agent.environment_id else None
            task = (await db.execute(select(TaskRow).where(TaskRow.id == row.task_id))).scalar_one_or_none() \
                if row.task_id else None
            goal = (await db.execute(select(GoalRow).where(GoalRow.id == row.goal_id))).scalar_one_or_none() \
                if row.goal_id else None
            attachments = (await db.execute(select(FileRow).where(FileRow.id.in_(task.attachment_ids))
                                            )).scalars().all() if task and task.attachment_ids else []
        attachments = [{"id": f.id, "path": f.path, "mime": f.mime, "size": f.size} for f in attachments]

        manifest_dict = build_session_manifest(
            project_id=pid, session_id=session_id, agent=agent, skills=skills,
            env_names=(env.env_names or []) if env else [], environment=env, task=task, goal=goal,
            attachments=attachments, mcp_connection_names=mcp_names,
        )

        try:
            choice = self._choose_runner(agent, goal.runner_preference if goal else None)
        except RunnerUnavailableError as e:
            await self._fail_session(session_id, str(e))
            raise HttpError(400, str(e)) from e

        # Fresh work dir + repo clones.
        work_dir = self._work_dir(session_id)
        self._remove_dirs(session_id)
        os.makedirs(work_dir)
        from agentos.services.connectors import work_branch
        branch = work_branch(task.id if task else None, goal.id if goal else None, session_id)
        mounts = await self._clone_repos(pid, work_dir, manifest_dict, agent.name, branch)
        if mounts:
            manifest_dict["mcpConnections"] = manifest_dict["mcpConnections"] + ["workspace"]
        sandbox = None
        if "shell" in manifest_dict["mcpConnections"]:
            sandbox = await self._open_sandbox(session_id, pid, agent.name, env, mounts)
            if sandbox is None:
                manifest_dict["mcpConnections"] = [n for n in manifest_dict["mcpConnections"] if n != "shell"]
        manifest = SessionManifest(**manifest_dict)

        async with get_session() as db:
            r = (await db.execute(select(SessionRow).where(SessionRow.id == session_id))).scalar_one()
            r.status, r.manifest, r.runner = "starting", manifest_dict, choice["kind"]
            await db.commit()
        self._emit(session_id, "status", {"status": "starting", "runner": choice["kind"]})
        await self._svc.activity.emit(
            project_id=pid, type="session", actor=agent.name, session_id=session_id,
            message=f"session started ({choice['kind']}: {choice['note']})",
            task_id=task.id if task else None, goal_id=goal.id if goal else None,
        )

        runtime = McpRuntime(session_id=session_id, manifest=manifest, services=self._svc,
                             on_tool_call=self._on_tool_call, on_status=self._on_status, mounts=mounts)
        runtime.sandbox = sandbox
        try:
            handle = await choice["runner"].provision(
                session_id=session_id, manifest=manifest, runtime=runtime, cwd=work_dir)
        except Exception as e:  # e.g. kiro-cli failed to spawn — don't leave it "starting"
            if sandbox:
                await sandbox.close()
            self._remove_dirs(session_id)
            await self._fail_session(session_id, f"runner failed to start: {e}")
            raise HttpError(500, f"runner failed to start: {e}") from e

        cancel = asyncio.Event()
        self._handles[session_id] = {"handle": handle, "taskId": row.task_id, "cancel": cancel,
                                     "sandbox": sandbox}
        async with get_session() as db:
            r = (await db.execute(select(SessionRow).where(SessionRow.id == session_id))).scalar_one()
            r.status, r.runtime_handle = "running", f"{choice['kind']}@{session_id[:8]}"
            await db.commit()
        self._emit(session_id, "status", {"status": "running"})
        asyncio.ensure_future(self._await_done(session_id, handle, cancel, task, goal, manifest, mounts))

    async def _await_done(self, session_id: str, handle: Any, cancel: asyncio.Event,
                          task: Any, goal: Any, manifest: Any, mounts: list[dict]) -> None:
        from agentos.runners.base import SessionOutcome
        commit_shas: list[str] = []
        try:
            done = asyncio.ensure_future(handle.done)
            cancelled = asyncio.ensure_future(cancel.wait())
            await asyncio.wait({done, cancelled}, return_when=asyncio.FIRST_COMPLETED)
            if done.done():
                cancelled.cancel()
                try:
                    outcome = done.result()
                except BaseException as e:
                    outcome = SessionOutcome(status="failed", summary=None, cost_usd=None,
                                             commit_shas=[], error=str(e) or type(e).__name__)
            else:
                done.cancel()
                reason = self._handles.get(session_id, {}).get("reason", "cancelled by operator")
                outcome = SessionOutcome(status="failed", summary=None, cost_usd=None,
                                         commit_shas=[], error=reason)

            # Commit + push git-write mounts (only after success; failures still destroy).
            if outcome.status == "ok" and any(m["permissions"] == "git-write" for m in mounts):
                await self._update_status(session_id, "committing")
                for m in mounts:
                    if m["permissions"] != "git-write":
                        continue
                    try:
                        sha = await self._commit_and_push(m, session_id)
                        if sha:
                            commit_shas.append(sha)
                    except Exception as e:
                        outcome = SessionOutcome(
                            status="failed", summary=outcome.summary, cost_usd=outcome.cost_usd,
                            commit_shas=[], error=f"commit/push failed in {m['mountPath']}: "
                                                  f"{redact_url_credentials(str(e), m.get('credential'))}")
                        break
        except Exception as e:  # never leave a session stuck "running"
            outcome = SessionOutcome(status="failed", summary=None, cost_usd=None,
                                     commit_shas=[], error=f"session teardown error: {e}")
        finally:
            # Destroy: runner handle, then the work dir. Nothing survives but pushed commits.
            try:
                await handle.destroy()
            except Exception:
                pass
            sandbox = self._handles.get(session_id, {}).get("sandbox")
            if sandbox:
                try:
                    await sandbox.close()
                except Exception:
                    pass
            self._remove_dirs(session_id)
            self._handles.pop(session_id, None)
            self._active.discard(session_id)

        try:
            await self._finish(session_id, outcome, commit_shas, task, goal, manifest)
        finally:
            if task:
                self._active_tasks.discard(task.id)
        if task:  # post the outcome to the Jira / GitLab issue the task came from (best effort)
            await self._svc.connectors.after_session(
                manifest.projectId, task.id, session_id, "done" if outcome.status == "ok" else "failed",
                outcome.summary or outcome.error, bool(commit_shas))

    async def _finish(self, session_id: str, outcome: Any, commit_shas: list[str],
                      task: Any, goal: Any, manifest: Any) -> None:
        final_status = "destroyed" if outcome.status == "ok" else "failed"
        async with get_session() as db:
            row = (await db.execute(select(SessionRow).where(SessionRow.id == session_id))).scalar_one_or_none()
            if row:
                row.status = final_status
                row.ended_at = datetime.now(timezone.utc).isoformat()
                row.cost_usd = outcome.cost_usd
                row.commit_shas = commit_shas
                row.summary = outcome.summary or outcome.error
                await db.commit()
        self._emit(session_id, "status", {"status": final_status, "outcome": {
            "status": outcome.status, "error": outcome.error, "commitShas": commit_shas}})

        commits = f" (commits: {', '.join(commit_shas)})" if commit_shas else ""
        note = outcome.summary or outcome.error or ""
        if task:
            await self._svc.tasks.append_activity(
                task.id, manifest.agent.name, f"session {final_status}{commits}" + (f": {note}" if note else ""))
        await self._svc.activity.emit(
            project_id=manifest.projectId, type="session", actor=manifest.agent.name,
            message=f"session {final_status}{commits}: {note}", session_id=session_id,
            task_id=task.id if task else None, goal_id=goal.id if goal else None,
        )

        if task:
            t = await self._svc.tasks.get(task.id)
            if t and t["status"] == "done":
                await self._notify("Task done", f"{t['name']} finished")
        if goal:
            if outcome.cost_usd:
                await self._svc.goals.add_spend(goal.id, outcome.cost_usd)
            # The orchestrator runs after every goal session, failed ones included,
            # so the stuck rail sees failures too.
            asyncio.ensure_future(self.start_goal_loop(goal.id))

    async def _notify(self, title: str, body: str) -> None:
        try:
            await self._svc.push.notify(title, body, "/inbox")
        except Exception:
            pass  # a push outage must never break session bookkeeping

    # ------------------------------------------------------------------
    # Git: clone at provision, commit + push at teardown
    # ------------------------------------------------------------------

    async def _clone_repos(self, project_id: str, work_dir: str, manifest: dict, actor: str,
                           branch: str) -> list[dict]:
        """Clone each granted repo. git-write mounts continue the task's / goal's work
        branch when it already exists, so reruns and goal sessions build on earlier work."""
        from agentos.acl.grants import normalize_path
        from agentos.db.models import Repo as RepoRow
        mounts: list[dict] = []
        for grant in manifest.get("repos") or []:
            async with get_session() as db:
                repo = (await db.execute(select(RepoRow).where(
                    RepoRow.project_id == project_id,
                    or_(RepoRow.id == grant["repoId"], RepoRow.name == grant["repoId"])))).scalars().first()
            if not repo:
                await self._svc.activity.emit(project_id=project_id, type="session", actor=actor,
                                              message=f"repo clone skipped: unknown repo {grant['repoId']}")
                continue
            mount = normalize_path(grant["mountPath"])
            if not mount or mount == "/":
                await self._svc.activity.emit(
                    project_id=project_id, type="session", actor=actor,
                    message=f"repo clone skipped for {repo.name}: invalid mountPath "
                            f"{grant['mountPath']} (escape denied)")
                continue
            remote, credential = repo.remote_url, None
            if repo.credential_secret_id:
                credential = await self._svc.secrets.get_value(repo.credential_secret_id)
                if credential and remote.startswith("https://"):
                    remote = "https://" + credential + "@" + remote[len("https://"):]
            target = os.path.join(work_dir, mount.lstrip("/"))
            # Git metadata lives outside the work dir (the checkout's .git is a pointer file), so
            # neither workspace tools nor the shell sandbox can read the credential or plant hooks.
            git_dir = os.path.join(work_dir + ".git-store", f"{len(mounts)}.git")
            os.makedirs(os.path.dirname(git_dir), exist_ok=True)
            try:
                start = branch if grant["permissions"] == "git-write" and await _git(
                    "ls-remote", "--heads", remote, branch, timeout=60) else repo.default_branch
                await _git("clone", "--depth", "1", "--branch", start, "--separate-git-dir", git_dir,
                           remote, target)
                await _git("--git-dir", git_dir, "remote", "set-url", "origin", repo.remote_url)
            except Exception as e:
                await self._svc.activity.emit(
                    project_id=project_id, type="session", actor=actor,
                    message=f"repo clone failed for {repo.name}: {redact_url_credentials(str(e), credential)}")
                continue
            mounts.append({"mountPath": mount, "permissions": grant["permissions"], "dir": target,
                           "repo": repo.name, "credential": credential, "branch": branch,
                           "gitDir": git_dir, "pushUrl": remote})
        return mounts

    async def _open_sandbox(self, session_id: str, project_id: str, actor: str, env: Any,
                            mounts: list[dict]) -> Any:
        """Start the session's shell sandbox; None (shell dropped, reason logged) if it can't."""
        from agentos.sandbox import RESERVED, SandboxError, open_sandbox
        from agentos.db.models import Secret as SecretRow

        async def note(msg: str) -> None:
            await self._svc.activity.emit(project_id=project_id, type="session", actor=actor,
                                          session_id=session_id, message=msg)
        binds = []
        for m in mounts:
            top = m["mountPath"].strip("/").split("/")[0]
            if top in RESERVED:
                await note(f"repo {m['repo']} not in the sandbox: mount path {m['mountPath']} is reserved")
                continue
            binds.append((m["dir"], m["mountPath"], m["permissions"] != "git-write"))
        # Environment secrets: only the names the agent's environment lists, purpose "env".
        secret_env: dict[str, str] = {}
        if env and env.env_names:
            async with get_session() as db:
                refs = (await db.execute(select(SecretRow).where(
                    SecretRow.project_id == project_id, SecretRow.purpose == "env",
                    SecretRow.name.in_(env.env_names)))).scalars().all()
            for r in refs:
                value = await self._svc.secrets.get_value(r.id)
                if value is not None:
                    secret_env[r.name] = value
        scratch = self._work_dir(session_id) + ".scratch"
        os.makedirs(scratch, exist_ok=True)
        try:
            sb = await open_sandbox(self._config, session_id, scratch, binds,
                                    network=bool(env and env.networking == "open"), env=secret_env)
        except SandboxError as e:
            await note(f"shell unavailable: {e}")
            return None
        if sb is None:
            await note("shell unavailable: no sandbox on this server (install Docker or bubblewrap)")
            return None
        await note(f"sandbox ready ({sb.kind}, network {'on' if sb.network else 'off'})")
        return sb

    async def _commit_and_push(self, mount: dict, session_id: str) -> str | None:
        g = ("--git-dir", mount["gitDir"], "--work-tree", mount["dir"])
        await _git(*g, "add", "-A")
        if not await _git(*g, "status", "--porcelain"):
            return None  # nothing to commit
        await _git(*g, "-c", "user.name=AgentOS", "-c", "user.email=agentos@local",
                   "commit", "-m", f"AgentOS session {session_id[:8]}")
        sha = await _git(*g, "rev-parse", "HEAD")
        # The work dir is destroyed next, so the commit must leave on a branch.
        await _git(*g, "push", mount["pushUrl"], f"HEAD:refs/heads/{mount['branch']}")
        return sha

    # ------------------------------------------------------------------
    # Cancel, restart recovery, shutdown
    # ------------------------------------------------------------------

    async def cancel(self, session_id: str, reason: str = "cancelled by operator") -> None:
        info = self._handles.get(session_id)
        if info:
            info["reason"] = reason
            info["cancel"].set()  # _await_done destroys the runner and tears down
            return
        s = await self.get(session_id)
        if not s:
            raise HttpError(404, "session not found")
        if s["status"] not in ACTIVE_STATUSES:
            raise HttpError(409, f"session already {s['status']}")
        await self._fail_session(session_id, reason)

    async def recover_orphans(self) -> int:
        """At boot: sessions left active by a previous process can never finish
        (their runner handles are gone). Mark them failed and drop their work dirs."""
        async with get_session() as db:
            rows = (await db.execute(select(SessionRow).where(SessionRow.status.in_(ACTIVE_STATUSES)))).scalars().all()
            for r in rows:
                r.status = "failed"
                r.ended_at = datetime.now(timezone.utc).isoformat()
                r.summary = "interrupted: the AgentOS server restarted while this session was active"
            await db.commit()
        from agentos.sandbox import cleanup_stale
        await cleanup_stale(self._config)  # sandbox containers of the crashed sessions
        for r in rows:
            self._remove_dirs(r.id)
            await self._svc.activity.emit(project_id=r.project_id, type="session", actor="system",
                                          message="session marked failed after server restart",
                                          session_id=r.id, task_id=r.task_id, goal_id=r.goal_id)
        return len(rows)

    async def shutdown(self, timeout: float = 10) -> None:
        """Server stop: cancel live sessions and give their teardown a moment to finish."""
        for sid in list(self._handles):
            await self.cancel(sid, reason="interrupted: the AgentOS server stopped")
        deadline = asyncio.get_event_loop().time() + timeout
        while self._active and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.1)

    # ------------------------------------------------------------------
    # Inbox + goal loop
    # ------------------------------------------------------------------

    async def resume_from_inbox(self, message_id: str, answer: dict) -> None:
        msg = await self._svc.inbox.get(message_id)
        if not msg:
            raise HttpError(404, "message not found")
        await self._svc.inbox.reply(message_id, body=answer.get("body"),
                                    selected_choice_id=answer.get("selectedChoiceId"))
        session_id = msg.get("sessionId")
        info = self._handles.get(session_id) if session_id else None
        if not info:
            return
        label = next((c["label"] for c in msg.get("choices", []) if c["id"] == answer.get("selectedChoiceId")), None)
        await info["handle"].inject_reply({**answer, "label": label})
        s = await self.get(session_id)
        await self._svc.activity.emit(
            project_id=s["projectId"], type="inbox", actor="human",
            message=f"answered: {label or answer.get('body') or ''}", session_id=session_id,
            task_id=s["taskId"], goal_id=s["goalId"],
        )

    async def start_goal_loop(self, goal_id: str) -> None:
        """Ask the orchestrator what's next and start that session."""
        goal = await self._svc.goals.get(goal_id)
        if not goal or not goal["dodApproved"] or goal["status"] != "active":
            return
        async with get_session() as db:
            agents = (await db.execute(select(AgentRow).where(AgentRow.project_id == goal["projectId"]))).scalars()
            allow_list = [{"id": a.id, "name": a.name} for a in agents if a.name not in GOAL_LOOP_EXCLUDED]
        pinned = await self._svc.connectors.goal_agent(goal_id)
        if pinned:
            allow_list = [a for a in allow_list if a["id"] == pinned] or allow_list

        decision = await self._svc.goals.orchestrate(goal_id, allow_list)
        await self._svc.activity.emit(
            project_id=goal["projectId"], type="goal", actor="orchestrator", goal_id=goal_id,
            message=f"orchestrator: {decision['action']} — {decision.get('summary', '')}")
        if decision["action"] == "complete":
            await self._notify("Goal complete", goal["title"])
        if decision["action"] != "continue" or not decision.get("nextAgentId"):
            sessions = [await self.get(i) for i in goal.get("sessionIds", [])]
            last = next((s["summary"] for s in reversed(sessions) if s and s.get("summary")), None)
            await self._svc.connectors.after_goal(
                goal["projectId"], goal_id, "completed" if decision["action"] == "complete" else "stopped",
                "\n\n".join(x for x in (decision.get("summary"), last) if x),
                any(s and s["commitShas"] for s in sessions))
            return
        try:
            session = await self.request(project_id=goal["projectId"],
                                         agent_id=decision["nextAgentId"], goal_id=goal_id)
            await self.start(session["id"])
        except HttpError as e:
            await self._svc.activity.emit(
                project_id=goal["projectId"], type="goal", actor="orchestrator", goal_id=goal_id,
                message=f"goal session failed to start: {e.message}")

    # ------------------------------------------------------------------
    # SSE pub/sub
    # ------------------------------------------------------------------

    def subscribe(self, session_id: str, callback: Callable) -> Callable:
        self._subscribers[session_id].append(callback)

        def unsub():
            try:
                self._subscribers[session_id].remove(callback)
            except ValueError:
                pass
        return unsub

    def _emit(self, session_id: str, event_type: str, data: dict) -> None:
        for cb in list(self._subscribers.get(session_id, [])):
            try:
                cb({"type": event_type, "data": data})
            except Exception:
                pass

    async def _on_tool_call(self, session_id: str, entry: dict) -> None:
        async with get_session() as db:
            row = (await db.execute(select(SessionRow).where(SessionRow.id == session_id))).scalar_one_or_none()
            if row:
                row.tool_call_log = (list(row.tool_call_log or []) + [entry])[-TOOL_LOG_CAP:]
                await db.commit()
        self._emit(session_id, "tool_call", entry)

    async def _on_status(self, session_id: str, status: str) -> None:
        await self._update_status(session_id, status)

    async def _update_status(self, session_id: str, status: str) -> None:
        async with get_session() as db:
            row = (await db.execute(select(SessionRow).where(SessionRow.id == session_id))).scalar_one_or_none()
            if not row or row.status in ("destroyed", "failed"):
                return  # terminal states are final; late runner callbacks must not revive them
            row.status = status
            await db.commit()
        self._emit(session_id, "status", {"status": status})

    async def _fail_session(self, session_id: str, error: str) -> None:
        """Mark a session failed before it ever got a runner (e.g. no LLM backend
        configured) and emit the matching status event."""
        async with get_session() as db:
            row = (await db.execute(select(SessionRow).where(SessionRow.id == session_id))).scalar_one_or_none()
            if row:
                row.status = "failed"
                row.ended_at = datetime.now(timezone.utc).isoformat()
                row.summary = error
                await db.commit()
        self._emit(session_id, "status", {"status": "failed"})


def _row_to_dict(r: SessionRow) -> dict:
    return {
        "id": r.id, "projectId": r.project_id, "agentId": r.agent_id,
        "taskId": r.task_id, "goalId": r.goal_id, "runner": r.runner,
        "status": r.status, "runtimeHandle": r.runtime_handle,
        "toolCallLog": r.tool_call_log or [], "startedAt": r.started_at,
        "endedAt": r.ended_at, "costUsd": r.cost_usd,
        "commitShas": r.commit_shas or [], "manifest": r.manifest, "summary": r.summary,
    }
