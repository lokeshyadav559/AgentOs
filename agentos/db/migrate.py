"""
Upgrades existing projects to the current default prompts and skills. Runs at
every server start; `python -m agentos.db.migrate` runs it by hand.
Idempotent; re-running changes nothing.

- A foundational / role prompt or skill body still equal to an earlier shipped
  default (hash match) gets the current text. Edited text is never touched.
- Default skills missing from a project are added, and wired to the default
  agents whose role prompt is the current default.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from agentos.config import load_config
from agentos.domain.defaults import default_skill_slugs
from agentos.prompts.prompts import FOUNDATIONAL_PROMPT, ROLE_PROMPTS, SKILLS

# sha256[:16] of every earlier shipped default (v2.0.0 = the TypeScript v0.1.0
# text). Add the old hash here whenever a default in prompts.py changes.
PREVIOUS_DEFAULTS: dict[str, set[str]] = {
    "foundational": {"dc04986655588e65", "c06b05334c45760a"},  # v2.0.0, PR #7
    "skill:plan-mode": {"28bb962ee0e71cf3"},       # v2.0.0
    "skill:code-change": {"6a26d38f736076f5"},     # PR #7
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


def run(db_path: str) -> dict:
    db = sqlite3.connect(db_path)
    try:
        with db:  # one transaction: all or nothing
            return upgrade_catalog(db)
    finally:
        db.close()


if __name__ == "__main__":
    print(f"done — {run(load_config().db_path)}")
