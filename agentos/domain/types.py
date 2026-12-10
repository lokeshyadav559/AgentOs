"""
Session manifest types: what a session is allowed to see and touch. Built in
agentos/acl/grants.py, rendered into the agent's prompt by
agentos/runners/base.py.
"""
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


class TaskStatus(str, Enum):
    todo = "todo"
    doing = "doing"
    review = "review"
    done = "done"


class Networking(str, Enum):
    open = "open"
    limited = "limited"


class GitPermission(str, Enum):
    git_read = "git-read"
    git_write = "git-write"


class RepoGrant(BaseModel):
    repoId: str
    mountPath: str
    permissions: GitPermission


class FilesystemGrant(BaseModel):
    folderPath: str
    canRead: bool
    canWrite: bool
    canDelete: bool


class SessionManifestAgent(BaseModel):
    id: str
    name: str
    title: str
    model: str
    foundationalPrompt: str
    rolePrompt: str
    skills: list[dict[str, Any]] = Field(default_factory=list)


class SessionManifestTask(BaseModel):
    id: str
    name: str
    description: str
    status: TaskStatus
    approvalGate: bool
    attachments: list[dict[str, Any]] = Field(default_factory=list)


class SessionManifestGoal(BaseModel):
    id: str
    title: str
    spec: str
    definitionOfDone: list[str] = Field(default_factory=list)
    progressLog: str = ""


class SessionManifestEnvironment(BaseModel):
    networking: Networking
    allowedHosts: list[str] = Field(default_factory=list)


class SessionManifest(BaseModel):
    sessionId: str
    projectId: str
    agent: SessionManifestAgent
    task: Optional[SessionManifestTask] = None
    goal: Optional[SessionManifestGoal] = None
    mcpConnections: list[str] = Field(default_factory=list)
    filesystemGrants: list[FilesystemGrant] = Field(default_factory=list)
    repos: list[RepoGrant] = Field(default_factory=list)
    environment: Optional[SessionManifestEnvironment] = None
    collaborationList: list[str] = Field(default_factory=list)
    inboxAccess: bool = False
    envNames: list[str] = Field(default_factory=list)
    runnerPreference: str = "inherit"
