"""
Data migrations. Idempotent; re-running changes nothing.

    python -m agentos.db.migrate catalog    # upgrade untouched defaults (runs at every server start)
    python -m agentos.db.migrate prompts    # TS-era legacy prompt text (back up agentos.db first)
    python -m agentos.db.migrate deepseek   # grok-4.6 placeholder → deepseek-chat

catalog:
- a foundational / role prompt or skill body still equal to a PREVIOUS
  default (hash match) is replaced by the current default — edited text is
  never touched;
- default skills missing from a project are added, and wired to the default
  agents whose role prompt is the current default.

prompts:
- strips the legacy reconstruction label from agent and template-step prompts;
- old shared foundational prompt → FOUNDATIONAL_PROMPT;
- old-style default role prompts ("You …") of known agents → ROLE_PROMPTS
  (custom agents keep theirs);
- plan-mode skill one-liner → PLAN_MODE_SKILL_BODY;
- compound-engineer-workflow steps without "Deliverable:" → current briefs.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys

from agentos.config import load_config
from agentos.domain.defaults import compound_engineer_steps, default_skill_slugs
from agentos.prompts.prompts import FOUNDATIONAL_PROMPT, PLAN_MODE_SKILL_BODY, ROLE_PROMPTS, SKILLS
from agentos.yaml_config import strip_prompt_notice

OLD_FOUNDATIONAL_SIGNATURE = "You are running inside AgentOS."
OLD_PLAN_MODE_BODY = "/plan — enter plan mode and produce an ordered implementation plan."
PLACEHOLDER_MODEL = "grok-4.6"
DEEPSEEK_WORKER_MODEL = "deepseek-chat"

# sha256[:16] of every earlier shipped default. Add the old hash here whenever a
# default in agentos/prompts/prompts.py changes.
PREVIOUS_DEFAULTS: dict[str, set[str]] = {
    "foundational": {"dc04986655588e65"},          # v2.0.0
    "skill:plan-mode": {"28bb962ee0e71cf3"},       # v2.0.0
    "role:plan": {"6a70058c52613a7b"},
    "role:spec": {"9c20a7b6c7ab5c7b"},
    "role:senior-dev": {"dd0551175a60e648"},
    "role:implementation-plan-executioner": {"23ad95cdbbf009f7"},
    "role:review-coordinator": {"d14551bf1f342127"},
    "role:feasibility": {"10c3e627b3f1830f"},
    "role:scope-guardian": {"7b0bca806a471819"},
    "role:coherence": {"42b121507f363075"},
    "role:plan-risk": {"9f01187ccac6a70c"},
    "role:librarian": {"603ebabbd0a4aaf5"},
    "role:customer-support": {"bd90e0f33bc0c991"},
    "role:diagnostic": {"4438b8465d0f656f"},
    "role:linkedin-content": {"4c2a0788bc10274b"},
    "role:default": {"7f8971f15734f07b"},
}


def _h(text: str | None) -> str:
    return hashlib.sha256((text or "").encode()).hexdigest()[:16]


def _is_old(key: str, text: str | None) -> bool:
    return _h(text) in PREVIOUS_DEFAULTS.get(key, ())


def upgrade_catalog(db: sqlite3.Connection) -> dict:
    stats = {"foundational": 0, "role": 0, "skills_added": 0, "skills_updated": 0, "skills_wired": 0}
    wiring = default_skill_slugs()
    for (pid,) in db.execute("SELECT id FROM projects").fetchall():
        by_slug = {slug: (sid, body) for sid, slug, body in
                   db.execute("SELECT id, slug, body FROM skills WHERE project_id=?", (pid,))}
        for slug, (name, body) in SKILLS.items():
            if slug not in by_slug:
                sid = f"skill-{slug}-{pid[:8]}"
                db.execute("INSERT INTO skills (id, project_id, name, slug, kind, body, file_path) "
                           "VALUES (?, ?, ?, ?, 'prompt', ?, NULL)", (sid, pid, name, slug, body))
                by_slug[slug] = (sid, body)
                stats["skills_added"] += 1
            elif _is_old(f"skill:{slug}", by_slug[slug][1]):
                db.execute("UPDATE skills SET body=? WHERE id=?", (body, by_slug[slug][0]))
                stats["skills_updated"] += 1

        for aid, name, foundational, role, skill_ids in db.execute(
                "SELECT id, name, foundational_prompt, role_prompt, skill_ids FROM agents WHERE project_id=?",
                (pid,)).fetchall():
            if _is_old("foundational", foundational):
                foundational = FOUNDATIONAL_PROMPT
                stats["foundational"] += 1
            if name in ROLE_PROMPTS and _is_old(f"role:{name}", role):
                role = ROLE_PROMPTS[name]
                stats["role"] += 1
            ids = json.loads(skill_ids or "[]")
            if name in ROLE_PROMPTS and role == ROLE_PROMPTS[name]:  # untouched default agent
                for slug in wiring.get(name, []):
                    sid = by_slug[slug][0]
                    if sid not in ids and slug not in ids:
                        ids.append(sid)
                        stats["skills_wired"] += 1
            db.execute("UPDATE agents SET foundational_prompt=?, role_prompt=?, skill_ids=? WHERE id=?",
                       (foundational, role, json.dumps(ids), aid))
    return stats


def _strip(text: str) -> tuple[str, bool]:
    out = strip_prompt_notice(text) or ""
    return out, out != text


def migrate_prompts(db: sqlite3.Connection) -> dict:
    stats = {"labels": 0, "foundational": 0, "role": 0, "skills": 0, "steps": 0}
    for aid, name, foundational, role in db.execute(
            "SELECT id, name, foundational_prompt, role_prompt FROM agents").fetchall():
        f, f_stripped = _strip(foundational)
        r, r_stripped = _strip(role)
        if OLD_FOUNDATIONAL_SIGNATURE in f:
            f = FOUNDATIONAL_PROMPT
            stats["foundational"] += 1
        if name in ROLE_PROMPTS and r.startswith("You "):
            r = ROLE_PROMPTS[name]
            stats["role"] += 1
        stats["labels"] += f_stripped or r_stripped
        if (f, r) != (foundational, role):
            db.execute("UPDATE agents SET foundational_prompt=?, role_prompt=? WHERE id=?", (f, r, aid))
            print(f"agent: {name} updated")

    cur = db.execute("UPDATE skills SET body=? WHERE slug='plan-mode' AND body=?",
                     (PLAN_MODE_SKILL_BODY, OLD_PLAN_MODE_BODY))
    stats["skills"] = cur.rowcount

    fresh = {s["name"]: s["prompt"] for s in compound_engineer_steps()}
    for tid, tname, steps_json in db.execute("SELECT id, name, steps FROM task_templates").fetchall():
        steps = json.loads(steps_json or "[]")
        changed = False
        for s in steps:
            prompt, stripped = _strip(s.get("prompt", ""))
            stats["labels"] += stripped
            new = fresh.get(s.get("name")) if tname == "compound-engineer-workflow" else None
            if new and prompt != new and "Deliverable:" not in prompt:
                prompt = new
                stats["steps"] += 1
            if prompt != s.get("prompt", ""):
                s["prompt"] = prompt
                changed = True
        if changed:
            db.execute("UPDATE task_templates SET steps=? WHERE id=?", (json.dumps(steps), tid))
            print(f"template: {tname} updated")
    return stats


def migrate_deepseek(db: sqlite3.Connection) -> dict:
    runner = db.execute("UPDATE agents SET runner_preference='inherit' WHERE model=? AND runner_preference='local'",
                        (PLACEHOLDER_MODEL,)).rowcount
    model = db.execute("UPDATE agents SET model=? WHERE model=?",
                       (DEEPSEEK_WORKER_MODEL, PLACEHOLDER_MODEL)).rowcount
    return {"model": model, "runner": runner}


def main(argv: list[str]) -> int:
    steps = {"catalog": upgrade_catalog, "prompts": migrate_prompts, "deepseek": migrate_deepseek}
    if len(argv) != 1 or argv[0] not in steps:
        print(f"usage: python -m agentos.db.migrate {{{'|'.join(steps)}}}", file=sys.stderr)
        return 2
    print(f"done — {run(load_config().db_path, steps[argv[0]])}")
    return 0


def run(db_path: str, step=upgrade_catalog) -> dict:
    db = sqlite3.connect(db_path)
    try:
        with db:  # one transaction: all or nothing
            return step(db)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
