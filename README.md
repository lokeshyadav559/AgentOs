# AgentOS

A personal **AgentOS**: a control plane + UI on top of Claude Agent SDK / Claude
managed agents. You set a goal or file a task, assign a scoped agent, and walk
away. Agents run in ephemeral sessions, do the work (plan, implement, review,
commit), and only message you when they are stuck or need a decision.

Built exactly per [`agentos-blueprint.md`](./agentos-blueprint.md)
(reconstructed from Danny Postma's talk *How I Built My Own AgentOS on Claude's
Agent SDK (So You Can Too)*). The reconstruction provenance is a docs/code
matter — agent-facing prompts never carry the label.
The reconstructed one-paragraph contracts are restructured along
DeepSeek-Harness-style agent-engineering lines (see the §8 revision note in
the blueprint): a foundational prompt with explicit sections for environment
facts, tool discipline, work management, communication, delegation, the
completion contract, error recovery and safety; role prompts with a
`Mission / Process / Deliverable / Exit criteria / Do not` skeleton; a
structured-decision orchestrator prompt; and a DoD-aware goal loop that
dispatches the specialist whose mission best matches the first unsatisfied
definition-of-done item (round-robin fallback).

> One-page operator story (§25 of the blueprint): You define agents (plan,
> senior-dev, …) with only the tools they need. You file a task or a goal.
> AgentOS starts a throwaway container, clones the allowed repo, injects
> allowed secrets, and lets that agent work. When it needs you, you get an
> inbox push. When it is done, the container is gone and a commit or a PR is
> left behind. Recurring jobs and webhooks use the same path. A feature
> template runs spec (you approve) → plan → multi-agent plan review → revise →
> implement with E2E → code review → fixes → wiki → you merge. A goal loop
> keeps dispatching specialists until the definition of done is checked, or
> spend/time/stuck rails stop it.

---

## Quickstart

```bash
pip install -e ".[dev]"
pytest                      # unit/regression suite

cd apps/web && pnpm install && pnpm build && cd ../..   # compile the PWA once

AGENTOS_DATA_DIR=./data python -m agentos.api.server    # control plane on http://127.0.0.1:3000
```

The first run prints an **operator token** — that is your single-operator login
for the UI (`http://127.0.0.1:3000`) and the CLI (`AGENTOS_TOKEN`).

A real LLM backend is required to run any session. Pick one with
`AGENTOS_LLM_BACKEND` (default `api`):

| Backend | Use when | Settings |
|---|---|---|
| `api` (BYOK) | you have your own provider keys | `ANTHROPIC_API_KEY` → Claude (Strands) for `claude-*` / planner models; `DEEPSEEK_API_KEY` (optional `DEEPSEEK_BASE_URL`) → DeepSeek for `deepseek-*` / worker models |
| `endpoint` | the Ericsson-provided LLM endpoint, or any OpenAI-compatible gateway | `AGENTOS_LLM_ENDPOINT_URL` (base URL; AgentOS calls `{url}/v1/chat/completions`), `AGENTOS_LLM_ENDPOINT_API_KEY` (sent as `Bearer`), optional `AGENTOS_LLM_ENDPOINT_MODEL` (overrides every agent's model) |
| `kiro` | you are a developer with a Kiro subscription | `kiro-cli` on `PATH` (or `kiro-cli.exe` on WSL) and logged in (`kiro-cli login`). Optional: `AGENTOS_KIRO_MODEL` (an id from `kiro-cli chat --list-models`; unset → Kiro's default), `AGENTOS_KIRO_USD_PER_CREDIT` (enables cost tracking / goal spend caps), `AGENTOS_KIRO_CLI` |

With `kiro`, each session runs `kiro-cli chat --no-interactive` in its work
dir with a generated agent config whose only tools are the AgentOS MCP tools.
Kiro reaches them at `{AGENTOS_PUBLIC_URL}/mcp` using a per-session bearer
token that is revoked when the session ends. Kiro's built-in shell, file and
sub-agent tools are not granted, so AgentOS grants remain the only way to
cause side effects. Usage is billed to the logged-in Kiro account. Your
global `~/.kiro` steering is still loaded into these sessions.

Without a usable backend, a session fails immediately with a clear error
(e.g. `deepseek model "deepseek-chat" requested but DEEPSEEK_API_KEY is not
set`) instead of appearing to succeed — there is no simulated/demo runner.

```bash
# CLI
export AGENTOS_URL=http://127.0.0.1:3000 AGENTOS_TOKEN=<token>
agentos help
agentos project create acme
agentos task create acme --name "Add dark mode" --agent default
agentos goal create acme --title "Ship search" --spec-file spec.md --cap 20
agentos pull acme -o agentos.yml && agentos push acme agentos.yml
```

## What is inside

| Surface | Where |
|---|---|
| Kanban tasks (`todo → doing → review → done`), approval gates, follow-up chains, schedule-at & recurring cron | UI → Tasks · API `POST /api/projects/:id/tasks` |
| `compound-engineer-workflow` template (9 steps, 4 plan reviewers incl. reconstructed `plan-risk`) and `bugfix-chain` (implement → plan → plan review → fix → E2E → human merge) | seeded per project |
| Goals / gauntlet loop: DoD draft + human approval, orchestrator after every session, spend / time / stuck-at-N rails | UI → Goals |
| Inbox: text + multiple-choice questions, reply resumes the waiting session, web push | UI → Inbox |
| Least privilege: per-agent MCP / repo / env / filesystem-folder / collaboration / network grants; default deny | UI → Agents, Environments, MCPs, Repos, Secrets |
| Skills: 8 seeded playbooks (`plan-mode`, `spec-template`, `review-report`, `code-change`, `root-cause`, `wiki-page`, `support-triage`, `linkedin-post`), each wired to the agents that use it and injected into their system prompt | UI → Skills · `agentos/prompts/prompts.py` |
| Collaboration: `collaborators.spawn` runs a listed agent as a parallel subtask; `collaborators.wait` returns its summary and attached reports (the review coordinator fans out to its 4 reviewers and consolidates) | MCP `agentos` |
| Model-driven cloud routing (BYOK): `claude-*` → Anthropic, `deepseek-*` → DeepSeek, workers default to `deepseek-chat`; or one deployment-wide backend (`endpoint` / `kiro`); `local` agents and cloud-busy routing use a local kiro-cli | `AGENTOS_LLM_BACKEND` · UI → Agents (model) · `agentos/runners/routing.py` |
| Persistent filesystem (R2-style): folder ACLs with separate read/write/delete, file browser + editor | UI → Files · MCP `r2-fs` |
| Webhook triggers (HMAC-signed) + cron automations | UI → Triggers, Automations · `POST /hooks/:id` |
| Live session viewer (SSE tool-call stream) + persisted tool logs + global activity feed | UI → Sessions, Activity |
| YAML-as-code (`agentos.yml`): push validates and applies agents / skills / environments / MCPs / repos / templates (upsert by name); pull renders live state, so pull after push is a no-op | `agentos push/pull` · `agentos/yaml_config` |
| PWA: installable, mobile-responsive inbox, web push | served by the same server |

## Architecture

```
 Human ── spec / task / goal / inbox reply
    ▼
 AgentOS control plane (this repo)      ┌──────────────┐
   UI · API · CLI · YAML · webhooks     │ persistence  │
   Kanban · Goals/orchestrator · Inbox  │ SQLite (SQLAlchemy) — Postgres-ready model
   Sessions · Scheduler · Secrets vault │ local blob dir (R2 stand-in, bucketKey)
    └───────────┬───────────────────────┴──────────────┘
                ▼
   Runner interface (§16): CloudClaudeRunner (Strands + Anthropic, needs
   ANTHROPIC_API_KEY) · DeepSeekRunner (BYOK, or any OpenAI-compatible
   endpoint, with harness hardening — stuck detection + context elision)
   · KiroRunner (kiro-cli headless; also the "local" runner). No usable
   backend → RunnerUnavailableError and the session fails immediately.
                ▼
   Ephemeral session: fresh work dir → clone granted repos (workspace
   MCP: git-read = read-only, git-write = writable) → attach granted MCPs
   → run → commit + push git-write mounts to agentos/session-<id> →
   DESTROY (runner + work dir). Nothing survives except pushed commits and
   fs-MCP writes. Sessions can be cancelled (POST /api/sessions/:id/cancel);
   sessions orphaned by a server crash are marked failed at boot.
```

**Environment adaptations (labeled in code, blueprint §3.4/§24):**

- **SQLite + SQLAlchemy (async)** instead of Postgres + Prisma — same
  relationships/fields (§19); swap the SQLite URL for a Postgres one to move.
- **Local encrypted vault** (AES-256-GCM, `providerRef: local-vault://<id>`)
  instead of Google Secret Manager — never store raw tokens.
- **Local blob dir** (with `bucketKey` columns) instead of Cloudflare R2 — swap
  `FileService` blob methods for an R2 client.

## Development

```bash
pip install -e ".[dev]"
python -m agentos.api.server     # dev server on :3000
cd apps/web && pnpm dev          # Vite dev server on :5173, proxies /api
pytest                           # unit/regression suite (tests/test_*.py)
```

CI (`.github/workflows/ci.yml`) runs these as staged jobs: `verify` (pytest)
→ `build-web` (compile the PWA) → `functional` (boots the server and checks
`/api/health`) → `deploy` / `docker` (only on `v*` tags).

## Releases

Pushing a version tag (`v2.0.0`) makes CI publish a **GitHub Release** with a
runnable bundle `agentos-<version>.tar.gz` (+ sha256) built from the staged
pipeline's artifacts:

```bash
git tag v2.0.0 && git push origin v2.0.0
```

The bundle contains the Python server source + CLI + PWA web UI plus the run
instructions (`RUNNING.md` inside the tarball): extract, `pip install
--no-cache-dir .`, then `AGENTOS_DATA_DIR=./data python -m agentos.api.server`.

## Docker

Prebuilt images are published to GHCR on version tags:

```bash
docker pull ghcr.io/lokeshyadav559/agentos:v2.0.0
docker run -d --name agentos -p 3000:3000 \
  -v agentos-data:/data \
  ghcr.io/lokeshyadav559/agentos:v2.0.0
docker logs agentos   # operator token printed at boot
```

Data (SQLite DB, vault keys, blobs, work dirs) lives in the `/data` volume.
The container runs as an unprivileged user. Pass an LLM backend with e.g.
`-e ANTHROPIC_API_KEY=... -e DEEPSEEK_API_KEY=...` or
`-e AGENTOS_LLM_BACKEND=endpoint -e AGENTOS_LLM_ENDPOINT_URL=... -e AGENTOS_LLM_ENDPOINT_API_KEY=...`
(the `kiro` backend needs a logged-in kiro-cli, so it is for local developer
runs rather than the image). Pin the operator token with `-e AGENTOS_OPERATOR_TOKEN=...`.

`AGENTOS_DATA_DIR` overrides the data directory (default `./data`).

## Upgrading from the TypeScript version

An existing data directory works as-is: same SQLite schema, data dir layout,
operator token, vault key and encrypted secrets.

At every start the server upgrades the project catalog in place: prompts
and skill bodies still equal to an earlier shipped default get the current
text, and missing default skills are added and wired to untouched default
agents. Anything you edited is left alone (`python -m agentos.db.migrate
catalog` runs the same step by hand).

Optional, idempotent TS-era migrations (back up `data/agentos.db` first):

```bash
python -m agentos.db.migrate prompts    # refresh old seeded prompt text
python -m agentos.db.migrate deepseek   # grok-4.6 placeholder workers → deepseek-chat
```

## Blueprint conformance

Phases 0–7 of §21 are implemented. Unknowns/deferred items follow §23
(labeled, not faked). Build rules §24 are followed: least privilege is
first-class, no extra chat products, no persisted containers, no raw cloud
credentials in agent hands, reconstructed prompts labeled.

Known gaps:

- No GitHub MCP server yet. Agents granted `github` simply don't get it.
  Code work goes through cloned repos and the workspace MCP.
- Agents have no shell, so they can't run a repo's tests. Environment
  secrets (`envNames`) are listed in the manifest but not injected, because
  nothing would consume them.
