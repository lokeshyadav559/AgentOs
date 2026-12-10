"""
agentos.yml: YAML-as-code for a project (blueprint §17, Phase 6). Port of
src/yaml/schema.ts + src/yaml/sync.ts.

push: parse -> validate -> upsert environments, mcp, repos, skills, agents,
templates by name (skills by slug). Upsert-only: rows missing from the YAML
are left alone (a projection, not a mirror). pull: render the live project
in a stable order, so pull after push is a no-op.

References stay as written: agent `skills` may be skill ids or slugs, `mcp`
may be connection ids or names. Session start resolves both.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from agentos.db.client import get_session
from agentos.db.models import (
    Agent as AgentRow, Environment as EnvRow, McpConnection as McpRow, Project as ProjectRow,
    Repo as RepoRow, Skill as SkillRow, TaskTemplate as TemplateRow,
)
from agentos.prompts.prompts import FOUNDATIONAL_PROMPT, RECONSTRUCTED_NOTICE


class YamlConfigError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Schema (unknown keys are ignored, as with zod objects)
# ---------------------------------------------------------------------------

class YamlGrant(BaseModel):
    folderPath: str
    canRead: bool = True
    canWrite: bool = False
    canDelete: bool = False


class YamlRepoGrant(BaseModel):
    repoId: str
    mount: str
    permissions: Literal["git-read", "git-write"] = "git-read"


class YamlAgent(BaseModel):
    title: Optional[str] = None
    model: Optional[str] = None
    skills: list[str] = Field(default_factory=list)
    mcp: list[str] = Field(default_factory=list)
    repos: list[YamlRepoGrant] = Field(default_factory=list)
    grants: list[YamlGrant] = Field(default_factory=list)
    collaboration: list[str] = Field(default_factory=list)
    environment: Optional[str] = None
    runner: Optional[Literal["cloud", "local", "inherit"]] = None
    inbox: Optional[bool] = None
    prompt: Optional[str] = None


class YamlSkill(BaseModel):
    name: Optional[str] = None
    kind: Literal["prompt", "file"] = "prompt"
    body: Optional[str] = None
    filePath: Optional[str] = None


class YamlEnvironment(BaseModel):
    networking: Literal["open", "limited"] = "limited"
    allowedHosts: list[str] = Field(default_factory=list)
    envNames: list[str] = Field(default_factory=list)


class YamlMcp(BaseModel):
    provider: Optional[str] = None
    url: Optional[str] = None
    credential: Optional[str] = None


class YamlRepo(BaseModel):
    remoteUrl: str
    mount: str
    credential: Optional[str] = None
    defaultBranch: str = "main"


class YamlStep(BaseModel):
    name: str
    agent: str
    approvalGate: bool = False
    prompt: Optional[str] = None


class YamlTemplate(BaseModel):
    variables: list[str] = Field(default_factory=list)
    steps: list[YamlStep]
    description: Optional[str] = None


class AgentosYaml(BaseModel):
    project: str = Field(min_length=1)
    agents: dict[str, YamlAgent] = Field(default_factory=dict)
    skills: dict[str, YamlSkill] = Field(default_factory=dict)
    environments: dict[str, YamlEnvironment] = Field(default_factory=dict)
    mcp: dict[str, YamlMcp] = Field(default_factory=dict)
    repos: dict[str, YamlRepo] = Field(default_factory=dict)
    templates: dict[str, YamlTemplate] = Field(default_factory=dict)


def parse_agentos_yaml(text: str) -> AgentosYaml:
    try:
        doc = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise YamlConfigError(f"YAML syntax error: {e}") from e
    if not isinstance(doc, dict):
        raise YamlConfigError("top level must be a mapping")
    try:
        return AgentosYaml.model_validate(doc)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"]) or "(root)"
        raise YamlConfigError(f"{where}: {first['msg']} ({e.error_count()} error(s))") from e


class _Dumper(yaml.SafeDumper):
    pass


def _str_presenter(dumper: yaml.SafeDumper, value: str):
    style = "|" if "\n" in value else None  # multi-line prompts as readable block scalars
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _str_presenter)


def render_agentos_yaml(doc: dict) -> str:
    return yaml.dump(doc, Dumper=_Dumper, sort_keys=False, indent=2, width=120,
                     allow_unicode=True, default_flow_style=False)


def strip_prompt_notice(prompt: Optional[str]) -> Optional[str]:
    if not prompt:
        return None
    if prompt.startswith(RECONSTRUCTED_NOTICE):
        return prompt[len(RECONSTRUCTED_NOTICE):].lstrip("\n")
    return prompt


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


# ---------------------------------------------------------------------------
# Push
# ---------------------------------------------------------------------------

async def push_yaml(project_id: str, doc: AgentosYaml) -> None:
    """Upsert every section in one transaction (all or nothing)."""
    async with get_session() as db:
        async def rows(model):
            return list((await db.execute(select(model).where(model.project_id == project_id))).scalars())

        def upsert(existing, table, **cols):
            if existing:
                for k, v in cols.items():
                    setattr(existing, k, v)
                return existing
            row = table(id=str(uuid.uuid4()), project_id=project_id, **cols)
            db.add(row)
            return row

        envs = {r.name: r for r in await rows(EnvRow)}
        for name, e in doc.environments.items():
            envs[name] = upsert(envs.get(name), EnvRow, name=name, networking=e.networking,
                                allowed_hosts=e.allowedHosts, env_names=e.envNames)

        mcps = {r.name: r for r in await rows(McpRow)}
        for name, m in doc.mcp.items():
            upsert(mcps.get(name), McpRow, name=name,
                   config=_drop_none({"provider": m.provider, "url": m.url}),
                   credential_secret_id=m.credential)

        repos = {r.name: r for r in await rows(RepoRow)}
        for name, r in doc.repos.items():
            upsert(repos.get(name), RepoRow, name=name, remote_url=r.remoteUrl, mount_path=r.mount,
                   credential_secret_id=r.credential, default_branch=r.defaultBranch)

        skills = {r.slug: r for r in await rows(SkillRow)}
        for slug, s in doc.skills.items():
            upsert(skills.get(slug), SkillRow, name=s.name or slug, slug=slug, kind=s.kind,
                   body=s.body, file_path=s.filePath)

        await db.flush()  # new environment ids are needed below (TS resolved them too early)
        agents = {r.name: r for r in await rows(AgentRow)}
        for name, a in doc.agents.items():
            existing = agents.get(name)
            upsert(
                existing, AgentRow, name=name, title=a.title or name, model=a.model or "claude-opus-4",
                foundational_prompt=FOUNDATIONAL_PROMPT,
                role_prompt=strip_prompt_notice(a.prompt) or "",
                skill_ids=a.skills, mcp_connection_ids=a.mcp,
                repo_access=[{"repoId": r.repoId, "mountPath": r.mount, "permissions": r.permissions}
                             for r in a.repos],
                filesystem_grants=[g.model_dump() for g in a.grants],
                collaboration_list=a.collaboration,
                environment_id=envs[a.environment].id if a.environment in envs else None,
                runner_preference=a.runner or "inherit",
                inbox_access=bool(a.inbox),
                created_at=existing.created_at if existing else datetime.now(timezone.utc).isoformat(),
            )

        templates = {r.name: r for r in await rows(TemplateRow)}
        for name, t in doc.templates.items():
            upsert(templates.get(name), TemplateRow, name=name, description=t.description or "",
                   variables=t.variables,
                   steps=[{"name": s.name, "agentName": s.agent,
                           "prompt": strip_prompt_notice(s.prompt) or "", "approvalGate": s.approvalGate}
                          for s in t.steps])
        await db.commit()


# ---------------------------------------------------------------------------
# Pull
# ---------------------------------------------------------------------------

async def project_to_yaml(project_id: str) -> dict:
    async with get_session() as db:
        project = (await db.execute(select(ProjectRow).where(ProjectRow.id == project_id))).scalar_one()

        async def rows(model, key):
            found = (await db.execute(select(model).where(model.project_id == project_id))).scalars()
            return sorted(found, key=lambda r: getattr(r, key).lower())

        envs, mcps, repos = await rows(EnvRow, "name"), await rows(McpRow, "name"), await rows(RepoRow, "name")
        skills, agents = await rows(SkillRow, "slug"), await rows(AgentRow, "name")
        templates = await rows(TemplateRow, "name")

    env_name = {e.id: e.name for e in envs}

    def agent_doc(a: AgentRow) -> dict:
        d = _drop_none({
            "title": a.title, "model": a.model,
            "skills": a.skill_ids or [], "mcp": a.mcp_connection_ids or [],
            "repos": [{"repoId": r["repoId"], "mount": r["mountPath"], "permissions": r["permissions"]}
                      for r in a.repo_access or []],
            "grants": a.filesystem_grants or [], "collaboration": a.collaboration_list or [],
            "runner": a.runner_preference, "inbox": a.inbox_access or None, "prompt": a.role_prompt,
        })
        d["environment"] = env_name.get(a.environment_id)  # explicit null when unset, as in TS
        return d

    return {
        "project": project.name,
        "agents": {a.name: agent_doc(a) for a in agents},
        "skills": {s.slug: _drop_none({"name": s.name, "kind": s.kind, "body": s.body, "filePath": s.file_path})
                   for s in skills},
        "environments": {e.name: {"networking": e.networking, "allowedHosts": e.allowed_hosts or [],
                                  "envNames": e.env_names or []} for e in envs},
        "mcp": {m.name: _drop_none({"provider": (m.config or {}).get("provider"),
                                    "url": (m.config or {}).get("url"),
                                    "credential": m.credential_secret_id}) for m in mcps},
        "repos": {r.name: _drop_none({"remoteUrl": r.remote_url, "mount": r.mount_path,
                                      "credential": r.credential_secret_id,
                                      "defaultBranch": r.default_branch}) for r in repos},
        "templates": {t.name: _drop_none({
            "description": t.description or None, "variables": t.variables or [],
            "steps": [_drop_none({"name": s["name"], "agent": s["agentName"],
                                  "approvalGate": s.get("approvalGate", False),
                                  "prompt": s.get("prompt") or None}) for s in t.steps or []],
        }) for t in templates},
    }
