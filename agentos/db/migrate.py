"""
Data migrations for databases created by older AgentOS (TS) builds.
Idempotent; re-running changes nothing. Back up data/agentos.db first.

    python -m agentos.db.migrate prompts    # refresh legacy prompt text
    python -m agentos.db.migrate deepseek   # grok-4.6 placeholder → deepseek-chat

prompts:
- strips the legacy reconstruction label from agent and template-step prompts;
- old shared foundational prompt → FOUNDATIONAL_PROMPT;
- old-style default role prompts ("You …") of known agents → ROLE_PROMPTS
  (custom agents keep theirs);
- plan-mode skill one-liner → PLAN_MODE_SKILL_BODY;
- compound-engineer-workflow steps without "Deliverable:" → current briefs.
"""
from __future__ import annotations

import json
import sqlite3
import sys

from agentos.config import load_config
from agentos.domain.defaults import compound_engineer_steps
from agentos.prompts.prompts import FOUNDATIONAL_PROMPT, PLAN_MODE_SKILL_BODY, ROLE_PROMPTS
from agentos.yaml_config import strip_prompt_notice

OLD_FOUNDATIONAL_SIGNATURE = "You are running inside AgentOS."
OLD_PLAN_MODE_BODY = "/plan — enter plan mode and produce an ordered implementation plan."
PLACEHOLDER_MODEL = "grok-4.6"
DEEPSEEK_WORKER_MODEL = "deepseek-chat"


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
    steps = {"prompts": migrate_prompts, "deepseek": migrate_deepseek}
    if len(argv) != 1 or argv[0] not in steps:
        print(f"usage: python -m agentos.db.migrate {{{'|'.join(steps)}}}", file=sys.stderr)
        return 2
    db = sqlite3.connect(load_config().db_path)
    try:
        with db:  # one transaction: all or nothing
            stats = steps[argv[0]](db)
    finally:
        db.close()
    print(f"done — {stats}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
