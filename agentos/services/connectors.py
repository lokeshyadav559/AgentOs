"""
Jira and GitLab connectors.

- connect: save a base URL + token (encrypted) per project and check it works.
- import: turn a Jira issue (KEY-123 or its URL) or a GitLab issue (its URL or
  group/project#12) into a task (starts right away) or a goal. GitLab issues
  also register the project's repo and give the agent write access to it.
- write-back: when the work ends, comment on the issue with the agent's
  summary; for GitLab also open (or reuse) a merge request from the work branch.

Jira: Cloud uses email + API token; Server / Data Center uses a personal
access token (leave email empty). GitLab: a personal access token with the
`api` scope.
"""
from __future__ import annotations

import base64
import json
import re
import uuid
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from sqlalchemy import select

from agentos.db.client import get_session
from agentos.db.models import KV, Agent as AgentRow, McpConnection, Repo as RepoRow
from agentos.errors import HttpError

PROVIDERS = ("jira", "gitlab")
TIMEOUT = 20
MAX_TEXT = 20_000      # issue description passed to the agent
MAX_COMMENTS = 10      # most recent issue comments passed to the agent
JIRA_KEY = re.compile(r"[A-Z][A-Z0-9_]*-\d+")


def work_branch(task_id: str | None, goal_id: str | None, session_id: str) -> str:
    """One branch per task or goal, so reruns and goal sessions build on each other."""
    if goal_id:
        return f"agentos/goal-{goal_id[:8]}"
    if task_id:
        return f"agentos/task-{task_id[:8]}"
    return f"agentos/session-{session_id[:8]}"


def detect_provider(ref: str) -> str:
    r = ref.strip()
    if JIRA_KEY.fullmatch(r) or "/browse/" in r:
        return "jira"
    if "/-/issues/" in r or re.fullmatch(r"[\w.\-/]+#\d+", r):
        return "gitlab"
    raise HttpError(400, "can't tell if this is a Jira or GitLab issue: use KEY-123, a Jira /browse/ URL, "
                         "a GitLab issue URL, or group/project#12")


def _clip(text: str | None, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n] + "\n…(truncated)"


class ConnectorService:
    def __init__(self, services: Any) -> None:
        self._svc = services

    # ------------------------------------------------------------------
    # Connections
    # ------------------------------------------------------------------

    async def _row(self, project_id: str, provider: str) -> McpConnection | None:
        async with get_session() as db:
            return (await db.execute(select(McpConnection).where(
                McpConnection.project_id == project_id, McpConnection.name == provider))).scalars().first()

    async def list(self, project_id: str) -> list[dict]:
        out = []
        for p in PROVIDERS:
            row = await self._row(project_id, p)
            cfg = (row.config or {}) if row else {}
            out.append({"provider": p, "url": cfg.get("url"), "email": cfg.get("email"),
                        "connected": bool(row and row.credential_secret_id)})
        return out

    async def connect(self, project_id: str, provider: str, url: str, token: str,
                      email: str | None = None) -> dict:
        if provider not in PROVIDERS:
            raise HttpError(400, f"unknown provider {provider}")
        url = url.strip().rstrip("/")
        if urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc:
            raise HttpError(400, "url must look like https://jira.example.com")
        if not token:
            raise HttpError(400, "token is required")
        headers = _headers(provider, token, email)
        me = await _call(provider, "GET", url + ("/rest/api/2/myself" if provider == "jira" else "/api/v4/user"),
                         headers)
        user = me.get("displayName") or me.get("name") or me.get("username") or me.get("emailAddress")

        row = await self._row(project_id, provider)
        cfg = dict((row.config or {}) if row else {})
        cfg.update({"provider": provider, "url": url})
        cfg["email"] = email or None
        if row and row.credential_secret_id:
            await self._svc.secrets.set_value(row.credential_secret_id, token)
            secret_id = row.credential_secret_id
        else:
            secret_id = (await self._svc.secrets.create_ref(project_id, f"{provider}-token", "mcp", token))["id"]
        if provider == "gitlab":  # clone/push credential for imported GitLab repos
            if cfg.get("repoSecretId"):
                await self._svc.secrets.set_value(cfg["repoSecretId"], f"oauth2:{token}")
            else:
                cfg["repoSecretId"] = (await self._svc.secrets.create_ref(
                    project_id, "gitlab-repo-token", "repo", f"oauth2:{token}"))["id"]
        async with get_session() as db:
            if row:
                row = await db.get(McpConnection, row.id)
                row.config, row.credential_secret_id = cfg, secret_id
            else:
                db.add(McpConnection(id=str(uuid.uuid4()), project_id=project_id, name=provider,
                                     config=cfg, credential_secret_id=secret_id))
            await db.commit()
        await self._svc.activity.emit(project_id=project_id, type="system", actor="operator",
                                      message=f"{provider} connected ({url}) as {user}")
        return {"provider": provider, "url": url, "email": cfg["email"], "connected": True, "user": user}

    async def _auth(self, project_id: str, provider: str) -> tuple[str | None, dict]:
        """(base url, headers) from the saved connection; (None, {}) if none."""
        row = await self._row(project_id, provider)
        if not row:
            return None, {}
        cfg = row.config or {}
        token = await self._svc.secrets.get_value(row.credential_secret_id) if row.credential_secret_id else None
        return cfg.get("url"), (_headers(provider, token, cfg.get("email")) if token else {})

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------

    async def import_issue(self, project_id: str, ref: str, *, provider: str | None = None, as_: str = "task",
                           agent_id: str | None = None, repo_id: str | None = None,
                           spend_cap_usd: float | None = None, confirm_no_cap: bool = False,
                           start: bool = False) -> dict:
        if as_ not in ("task", "goal"):
            raise HttpError(400, "as must be task or goal")
        if as_ == "goal" and spend_cap_usd is None and not confirm_no_cap:
            raise HttpError(400, "a spend cap is required for goals (or confirmNoCap)")
        provider = provider or detect_provider(ref)
        issue = await (self._jira_issue if provider == "jira" else self._gitlab_issue)(project_id, ref.strip())
        agent = await self._agent(project_id, agent_id)

        if issue.get("repo"):
            repo_id = await self._ensure_repo(project_id, issue["repo"])
        if repo_id:
            await self._grant_repo(project_id, agent, repo_id)

        notes = "\n".join(f"- {c}" for c in issue["comments"]) or "(none)"
        body = (f"Imported from {issue['label']}: {issue['url']}\n{issue['meta']}\n\n"
                f"{issue['text'] or '(no description)'}\n\n## Recent comments\n{notes}\n\n"
                f"When you finish, your final summary is posted back to the issue as a comment.")
        source = {"provider": provider, "key": issue["key"], "title": issue["title"], "url": issue["url"],
                  "agentId": agent.id, **issue["write"]}
        title = f"{issue['key']}: {issue['title']}"

        if as_ == "task":
            item = await self._svc.tasks.create(project_id, {
                "name": title, "description": body, "assigneeAgentId": agent.id, "scheduleKind": "now"})
            kind_id = ("task", item["id"])
        else:
            dod = self._svc.goals.draft_dod(issue["text"] or "") or [f"{issue['title']} is done and verified"]
            item = await self._svc.goals.create({
                "projectId": project_id, "title": title, "spec": body, "definitionOfDone": dod,
                "spendCapUsd": spend_cap_usd})
            kind_id = ("goal", item["id"])
        await _kv_set(f"source:{kind_id[0]}:{kind_id[1]}", source)
        await self._svc.activity.emit(
            project_id=project_id, type=kind_id[0], actor="operator",
            message=f"imported {issue['label']} as {kind_id[0]} for {agent.name}",
            **{f"{kind_id[0]}_id": kind_id[1]})
        if as_ == "goal" and start:
            import asyncio
            item = await self._svc.goals.approve_dod(item["id"])
            asyncio.ensure_future(self._svc.sessions.start_goal_loop(item["id"]))
        return {"kind": kind_id[0], kind_id[0]: item, "source": source}

    async def _agent(self, project_id: str, agent_id: str | None) -> AgentRow:
        async with get_session() as db:
            q = select(AgentRow).where(AgentRow.project_id == project_id)
            q = q.where(AgentRow.id == agent_id) if agent_id else q.where(AgentRow.name == "default")
            agent = (await db.execute(q)).scalars().first()
        if not agent:
            raise HttpError(404, "agent not found" if agent_id else "no agent given and no 'default' agent")
        return agent

    async def _jira_issue(self, project_id: str, ref: str) -> dict:
        m = JIRA_KEY.search(ref)
        if not m:
            raise HttpError(400, f"no Jira issue key in {ref!r}")
        key = m.group(0)
        base, headers = await self._auth(project_id, "jira")
        if ref.startswith(("http://", "https://")):  # a URL also works without a saved connection
            base = ref.split("/browse/")[0].rstrip("/")
        if not base:
            raise HttpError(400, "connect Jira first, or paste the full issue URL")
        f = (await _call("jira", "GET", f"{base}/rest/api/2/issue/{key}"
                         "?fields=summary,description,status,issuetype,priority,labels,comment", headers))["fields"]
        comments = [f"{c.get('author', {}).get('displayName', '?')} ({c.get('created', '')[:10]}): "
                    f"{_clip(c.get('body'), 2000)}" for c in (f.get("comment") or {}).get("comments", [])[-MAX_COMMENTS:]]
        meta = " · ".join(x for x in [
            (f.get("issuetype") or {}).get("name"), (f.get("priority") or {}).get("name"),
            "status: " + (f.get("status") or {}).get("name", "?"),
            ("labels: " + ", ".join(f["labels"])) if f.get("labels") else None] if x)
        return {"key": key, "title": f.get("summary") or key, "url": f"{base}/browse/{key}",
                "label": f"Jira {key}", "text": _clip(f.get("description"), MAX_TEXT), "meta": meta,
                "comments": comments, "write": {"base": base, "issue": key}}

    async def _gitlab_issue(self, project_id: str, ref: str) -> dict:
        base, headers = await self._auth(project_id, "gitlab")
        m = re.match(r"(https?://[^/]+)/(.+?)/-/issues/(\d+)", ref)
        if m:
            base, path, iid = m.group(1), m.group(2), m.group(3)
        else:
            m = re.fullmatch(r"([\w.\-/]+)#(\d+)", ref)
            if not m:
                raise HttpError(400, f"not a GitLab issue reference: {ref!r}")
            path, iid = m.group(1), m.group(2)
            if not base:
                raise HttpError(400, "connect GitLab first, or paste the full issue URL")
        api = f"{base}/api/v4/projects/{quote(path, safe='')}"
        proj = await _call("gitlab", "GET", api, headers)
        it = await _call("gitlab", "GET", f"{api}/issues/{iid}", headers)
        notes = await _call("gitlab", "GET", f"{api}/issues/{iid}/notes?sort=asc&per_page=100", headers)
        comments = [f"{n.get('author', {}).get('name', '?')} ({n.get('created_at', '')[:10]}): "
                    f"{_clip(n.get('body'), 2000)}" for n in notes if not n.get("system")][-MAX_COMMENTS:]
        meta = " · ".join(x for x in [f"state: {it.get('state')}",
                                     ("labels: " + ", ".join(it["labels"])) if it.get("labels") else None] if x)
        name = proj["path_with_namespace"].replace("/", "-")
        return {"key": f"{proj['path_with_namespace']}#{iid}", "title": it.get("title") or f"#{iid}",
                "url": it.get("web_url") or ref, "label": f"GitLab {proj['path_with_namespace']}#{iid}",
                "text": _clip(it.get("description"), MAX_TEXT), "meta": meta, "comments": comments,
                "repo": {"name": name, "remoteUrl": proj["http_url_to_repo"],
                         "defaultBranch": proj.get("default_branch") or "main"},
                "write": {"base": base, "projectId": proj["id"], "iid": int(iid), "repoName": name,
                          "targetBranch": proj.get("default_branch") or "main"}}

    async def _ensure_repo(self, project_id: str, repo: dict) -> str:
        row = await self._row(project_id, "gitlab")
        cred = (row.config or {}).get("repoSecretId") if row else None
        async with get_session() as db:
            existing = (await db.execute(select(RepoRow).where(
                RepoRow.project_id == project_id, RepoRow.name == repo["name"]))).scalars().first()
            if existing:
                return existing.id
            rid = str(uuid.uuid4())
            db.add(RepoRow(id=rid, project_id=project_id, name=repo["name"], remote_url=repo["remoteUrl"],
                           mount_path=f"/{repo['name']}", credential_secret_id=cred,
                           default_branch=repo["defaultBranch"]))
            await db.commit()
        return rid

    async def _grant_repo(self, project_id: str, agent: AgentRow, repo_id: str) -> None:
        async with get_session() as db:
            repo = await db.get(RepoRow, repo_id)
            a = await db.get(AgentRow, agent.id)
            if not repo or repo.project_id != project_id:
                raise HttpError(404, "repo not found")
            grants = list(a.repo_access or [])
            if any(g.get("repoId") in (repo.id, repo.name) for g in grants):
                return
            a.repo_access = grants + [{"repoId": repo.id, "mountPath": repo.mount_path, "permissions": "git-write"}]
            await db.commit()
        await self._svc.activity.emit(project_id=project_id, type="system", actor="operator",
                                      message=f"gave {agent.name} write access to repo {repo.name}")

    # ------------------------------------------------------------------
    # Write-back
    # ------------------------------------------------------------------

    async def goal_agent(self, goal_id: str) -> str | None:
        """Imported goals stay with the agent the operator picked (it has the repo access)."""
        src = await _kv_get(f"source:goal:{goal_id}")
        return src.get("agentId") if src else None

    async def after_session(self, project_id: str, task_id: str | None, session_id: str, status: str,
                            summary: str | None, had_commits: bool) -> None:
        src = await _kv_get(f"source:task:{task_id}") if task_id else None
        if src:
            await self._write_back(project_id, src, f"AgentOS session {status}", summary,
                                   work_branch(task_id, None, session_id), had_commits)

    async def after_goal(self, project_id: str, goal_id: str, action: str, summary: str | None,
                         had_commits: bool) -> None:
        src = await _kv_get(f"source:goal:{goal_id}")
        if src:
            await self._write_back(project_id, src, f"AgentOS goal {action}", summary,
                                   work_branch(None, goal_id, ""), had_commits)

    async def _write_back(self, project_id: str, src: dict, headline: str, summary: str | None,
                          branch: str, had_commits: bool) -> None:
        provider = src["provider"]
        try:
            base, headers = await self._auth(project_id, provider)
            if not headers or base != src["base"]:
                await self._log(project_id, f"{provider} write-back skipped for {src['key']}: not connected")
                return
            lines = [f"**{headline}**", "", summary or "(no summary)"]
            if provider == "gitlab":
                api = f"{base}/api/v4/projects/{src['projectId']}"
                if had_commits and await self._branch_exists(api, headers, branch):
                    lines += ["", f"Merge request: {await self._merge_request(api, headers, src, branch, summary)}"]
                await _call(provider, "POST", f"{api}/issues/{src['iid']}/notes", headers,
                            {"body": "\n".join(lines)})
            else:
                if had_commits:
                    lines += ["", f"Changes are on branch {branch}."]
                await _call(provider, "POST", f"{base}/rest/api/2/issue/{src['issue']}/comment", headers,
                            {"body": "\n".join(lines).replace("**", "*")})  # Jira wiki bold
            await self._log(project_id, f"posted the outcome to {provider} {src['key']}")
        except Exception as e:  # write-back must never break session bookkeeping
            await self._log(project_id, f"{provider} write-back failed for {src['key']}: {e}")

    async def _branch_exists(self, api: str, headers: dict, branch: str) -> bool:
        try:
            await _call("gitlab", "GET", f"{api}/repository/branches/{quote(branch, safe='')}", headers)
            return True
        except HttpError as e:
            if e.status == 404:
                return False
            raise

    async def _merge_request(self, api: str, headers: dict, src: dict, branch: str, summary: str | None) -> str:
        existing = await _call("gitlab", "GET", f"{api}/merge_requests?state=opened&source_branch={quote(branch)}",
                               headers)
        if existing:
            return existing[0]["web_url"]
        mr = await _call("gitlab", "POST", f"{api}/merge_requests", headers, {
            "source_branch": branch, "target_branch": src["targetBranch"],
            "title": f"Draft: {src['title']}", "remove_source_branch": True,
            "description": f"Closes #{src['iid']}\n\n{summary or ''}"})
        return mr["web_url"]

    async def _log(self, project_id: str, message: str) -> None:
        await self._svc.activity.emit(project_id=project_id, type="system", actor="connector", message=message)


def _headers(provider: str, token: str | None, email: str | None) -> dict:
    if not token:
        return {}
    if provider == "gitlab":
        return {"PRIVATE-TOKEN": token}
    if email:  # Jira Cloud: email + API token
        return {"Authorization": "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()}
    return {"Authorization": f"Bearer {token}"}  # Jira Server / Data Center personal access token


async def _call(provider: str, method: str, url: str, headers: dict, body: dict | None = None) -> Any:
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as c:
            r = await c.request(method, url, headers={"Accept": "application/json", **headers}, json=body)
    except httpx.HTTPError as e:
        raise HttpError(502, f"{provider}: cannot reach {urlparse(url).netloc} ({type(e).__name__})") from e
    if r.status_code in (401, 403):
        if not headers:
            raise HttpError(400, f"{provider} requires sign-in for this: connect {provider} first")
        raise HttpError(400, f"{provider} rejected the credentials ({r.status_code}); check the URL and token")
    if r.status_code == 404:
        raise HttpError(404, f"{provider}: not found (or no access): {urlparse(url).path}")
    if not r.is_success:
        raise HttpError(502, f"{provider} API error {r.status_code}: {r.text[:300]}")
    return r.json() if r.content else {}


async def _kv_get(key: str) -> dict | None:
    async with get_session() as db:
        row = await db.get(KV, key)
    return json.loads(row.value) if row else None


async def _kv_set(key: str, value: dict) -> None:
    async with get_session() as db:
        row = await db.get(KV, key)
        if row:
            row.value = json.dumps(value)
        else:
            db.add(KV(key=key, value=json.dumps(value)))
        await db.commit()
