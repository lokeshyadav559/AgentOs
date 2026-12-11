"""
What every new project starts with: agents, environments, skills, tool
connections and task templates.
"""
from agentos.prompts.prompts import FOUNDATIONAL_PROMPT, ROLE_PROMPTS, SKILLS
from agentos.runners.models import DEFAULT_MODELS


def _home_grant(slug: str) -> dict:
    return {"folderPath": f"/agents/{slug}", "canRead": True, "canWrite": True, "canDelete": True}


_GOAL_GRANT = {"folderPath": "/goals/", "canRead": True, "canWrite": True, "canDelete": False}
_WIKI_GRANT = {"folderPath": "/wiki", "canRead": True, "canWrite": True, "canDelete": False}

_PLANNER = DEFAULT_MODELS["planner"]
_WORKER = DEFAULT_MODELS["worker"]


def _sk(*slugs: str) -> list[str]:
    return [f"skill-{s}" for s in slugs]  # resolved to per-project skill ids at seed time


# Agents that get the shell sandbox by default (also used to upgrade existing projects).
SHELL_AGENTS = ("default", "senior-dev", "implementation-plan-executioner", "diagnostic")


# Default skill wiring by agent name (also used to upgrade existing projects).
def default_skill_slugs() -> dict[str, list[str]]:
    return {a["name"]: [s.removeprefix("skill-") for s in a["skill_ids"]]
            for a in project_defaults("")["agents"]}


def project_defaults(project_id: str) -> dict:
    env_none = "limited-none"
    env_open = "open"

    environments = [
        {"project_id": project_id, "name": "limited-none", "networking": "limited",
         "allowed_hosts": ["api.front.com"], "env_names": []},
        {"project_id": project_id, "name": "open", "networking": "open",
         "allowed_hosts": [], "env_names": []},
    ]

    skills = [
        {"project_id": project_id, "name": name, "slug": slug, "kind": "prompt", "body": body, "file_path": None}
        for slug, (name, body) in SKILLS.items()
    ]

    mcp_connections = [
        {"project_id": project_id, "name": "agentos", "config": {"builtin": True}, "credential_secret_id": None},
        {"project_id": project_id, "name": "inbox", "config": {"builtin": True}, "credential_secret_id": None},
        {"project_id": project_id, "name": "r2-fs", "config": {"builtin": True}, "credential_secret_id": None},
        {"project_id": project_id, "name": "shell", "config": {"builtin": True}, "credential_secret_id": None},
        {"project_id": project_id, "name": "github", "config": {"provider": "github", "url": "https://api.github.com"}, "credential_secret_id": None},
        {"project_id": project_id, "name": "front", "config": {"provider": "front", "url": "https://api.front.com"}, "credential_secret_id": None},
    ]

    def agent(name, title, model, role=None, mcp=None, grants=None, collab=None,
              env=None, runner="inherit", inbox=False, skills_list=None):
        return {
            "project_id": project_id,
            "name": name, "title": title, "model": model,
            "foundational_prompt": FOUNDATIONAL_PROMPT,
            "role_prompt": role or ROLE_PROMPTS.get(name, ROLE_PROMPTS["default"]),
            "skill_ids": skills_list or [],
            "mcp_connection_ids": mcp or ["agentos", "inbox", "r2-fs"],
            "repo_access": [],
            "filesystem_grants": grants or [_home_grant(name), _GOAL_GRANT],
            "collaboration_list": collab or [],
            "environment_id": env or env_none,
            "runner_preference": runner,
            "inbox_access": inbox,
        }

    agents = [
        agent("default", "Default workhorse", _WORKER, env=env_open, skills_list=_sk("code-change"),
              mcp=["agentos", "inbox", "r2-fs", "shell"]),
        agent("plan", "Plan agent", _PLANNER, role=ROLE_PROMPTS["plan"],
              skills_list=_sk("plan-mode"), runner="cloud"),
        agent("spec", "Spec agent", _PLANNER, role=ROLE_PROMPTS["spec"], runner="cloud", inbox=True,
              skills_list=_sk("spec-template")),
        agent("senior-dev", "Senior developer", _WORKER, role=ROLE_PROMPTS["senior-dev"],
              mcp=["agentos", "inbox", "r2-fs", "github", "shell"], env=env_open, skills_list=_sk("code-change")),
        agent("implementation-plan-executioner", "Implementation plan executioner", _WORKER,
              role=ROLE_PROMPTS["implementation-plan-executioner"],
              mcp=["agentos", "inbox", "r2-fs", "github", "shell"], env=env_open, skills_list=_sk("code-change")),
        agent("review-coordinator", "Review coordinator", _PLANNER,
              role=ROLE_PROMPTS["review-coordinator"],
              collab=["feasibility", "scope-guardian", "coherence", "plan-risk"], runner="cloud",
              skills_list=_sk("review-report")),
        agent("feasibility", "Feasibility reviewer", _PLANNER, role=ROLE_PROMPTS["feasibility"], runner="cloud",
              skills_list=_sk("review-report")),
        agent("scope-guardian", "Scope guardian", _PLANNER, role=ROLE_PROMPTS["scope-guardian"], runner="cloud",
              skills_list=_sk("review-report")),
        agent("coherence", "Coherence reviewer", _PLANNER, role=ROLE_PROMPTS["coherence"], runner="cloud",
              skills_list=_sk("review-report")),
        agent("plan-risk", "Plan risk reviewer", _PLANNER, role=ROLE_PROMPTS["plan-risk"], runner="cloud",
              skills_list=_sk("review-report")),
        agent("librarian", "Librarian", _WORKER, role=ROLE_PROMPTS["librarian"],
              grants=[_home_grant("librarian"), _WIKI_GRANT], env=env_open, skills_list=_sk("wiki-page")),
        agent("customer-support", "Customer support", _WORKER, role=ROLE_PROMPTS["customer-support"],
              mcp=["agentos", "inbox", "front"], env=env_none, inbox=True, skills_list=_sk("support-triage")),
        agent("diagnostic", "Bug diagnostic", _WORKER, role=ROLE_PROMPTS["diagnostic"],
              mcp=["agentos", "inbox", "r2-fs", "github", "shell"], env=env_open, skills_list=_sk("root-cause")),
        agent("linkedin-content", "LinkedIn content", _WORKER,
              role=ROLE_PROMPTS["linkedin-content"], env=env_none, skills_list=_sk("linkedin-post")),
    ]

    templates = [
        {
            "project_id": project_id,
            "name": "compound-engineer-workflow",
            "description": "Full feature build: spec (you approve) → plan → plan review → revise → implement → code review → fixes → wiki → your PR review.",
            "variables": ["branchName", "featureTitle"],
            "steps": compound_engineer_steps(),
        }
    ]

    return {"agents": agents, "environments": environments, "skills": skills,
            "mcp_connections": mcp_connections, "templates": templates}


def compound_engineer_steps() -> list[dict]:
    return [
        {"name": 'Write a spec', "agentName": 'spec',
         "prompt": 'Write a detailed feature specification for {{featureTitle}} (branch {{branchName}}). Deliverable: a spec file attached to the task with context, requirements, acceptance criteria and an out-of-scope list. Exit: the spec is attached and awaiting human approval — do not mark the task done.',
         "approvalGate": True},
        {"name": 'Plan', "agentName": 'plan',
         "prompt": 'Turn the approved spec for {{featureTitle}} (branch {{branchName}}) into a concrete, ordered implementation plan. Deliverable: a plan file attached to the task. Exit: the plan is attached and the task is finished. Do not implement.',
         "approvalGate": False},
        {"name": 'Plan review', "agentName": 'review-coordinator',
         "prompt": 'Spawn the plan-review specialists (feasibility, scope-guardian, coherence, plan-risk) for the plan of {{featureTitle}}. Deliverable: a consolidated report with must-fix / should-fix items, attached to the task. Exit: every specialist reported and the consolidation is attached. Do not fix anything yourself.',
         "approvalGate": False},
        {"name": 'Revise plan', "agentName": 'plan',
         "prompt": 'Revise the plan for {{featureTitle}} using the consolidated plan review (must-fix, then should-fix). Deliverable: the revised plan attached to the task. Exit: every must-fix is addressed in the revised plan and the task is finished.',
         "approvalGate": False},
        {"name": 'Implementation', "agentName": 'implementation-plan-executioner',
         "prompt": "Implement {{featureTitle}} on branch {{branchName}} exactly per the revised plan. Deliverable: a committed implementation. Exit: all plan steps implemented, the repo's E2E tests run and surfaced issues fixed, work committed, task finished.",
         "approvalGate": False},
        {"name": 'Code review', "agentName": 'review-coordinator',
         "prompt": 'Spawn the code-review specialists for the implementation of {{featureTitle}} on branch {{branchName}}. Deliverable: a consolidated report with must-fix / should-fix items, attached to the task. Exit: every specialist reported and the consolidation is attached. Do not fix anything yourself.',
         "approvalGate": False},
        {"name": 'Apply review fixes', "agentName": 'senior-dev',
         "prompt": 'Apply the consolidated code-review fixes (must-fix, then should-fix) for {{featureTitle}} on branch {{branchName}}. Deliverable: committed fixes. Exit: must-fix items resolved, E2E re-run and passing, work committed, task finished.',
         "approvalGate": False},
        {"name": 'Librarian', "agentName": 'librarian',
         "prompt": 'Update the internal wiki to reflect how the codebase actually works after {{featureTitle}} on branch {{branchName}}. Deliverable: wiki pages describing the post-change state. Exit: wiki updated, task finished. Do not change product code.',
         "approvalGate": False},
        {"name": 'Human PR review', "agentName": 'human',
         "prompt": 'Review the PR for {{featureTitle}} on branch {{branchName}}; merge when satisfied.',
         "approvalGate": True},
    ]


def bugfix_chain_steps() -> list[dict]:
    return [
        {"name": 'Implement fix', "agentName": 'implementation-plan-executioner',
         "prompt": 'Implement the fix for {{featureTitle}} on branch {{branchName}}.\nContext: {{bugContext}}',
         "approvalGate": False},
        {"name": 'Plan', "agentName": 'plan',
         "prompt": 'Turn the fix into a concrete plan for {{featureTitle}} on branch {{branchName}}.',
         "approvalGate": False},
        {"name": 'Plan review', "agentName": 'review-coordinator',
         "prompt": 'Review the fix plan ({{featureTitle}}, branch {{branchName}}) with the plan-review specialists; consolidate must-fix / should-fix.',
         "approvalGate": False},
        {"name": 'Apply review fixes', "agentName": 'senior-dev',
         "prompt": 'Apply the consolidated review fixes for {{featureTitle}} on branch {{branchName}}. Commit.',
         "approvalGate": False},
        {"name": 'E2E verification', "agentName": 'implementation-plan-executioner',
         "prompt": "Run the repo's existing E2E tests for {{featureTitle}} on branch {{branchName}}; fix what they surface; commit.",
         "approvalGate": False},
        {"name": 'Human merge', "agentName": 'human',
         "prompt": 'Review and merge the bug fix for {{featureTitle}} on branch {{branchName}}.',
         "approvalGate": True},
    ]
