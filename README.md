# AgentOS

A personal control plane for AI agents. You create a task or a goal, give it
to an agent, and walk away. Each agent runs in a throwaway session with only
the access you granted, does the work (spec, plan, code, review, docs), and
messages your inbox only when it needs a decision.

## Run it

Needs Python 3.12+, git, and Node 22 with pnpm (for the web UI).

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pnpm install && pnpm build:web          # build the web UI once

python -m agentos.api.server            # http://127.0.0.1:3000
```

Log in with the operator token printed at startup (or set
`AGENTOS_OPERATOR_TOKEN` yourself). Data is stored in `./data`
(`AGENTOS_DATA_DIR` changes it).

### Pick an LLM backend

Agents need one. Without it, tasks fail with a "not started" reason on the task.

| Backend | Set |
|---|---|
| Kiro subscription (local dev) | `AGENTOS_LLM_BACKEND=kiro`, with `kiro-cli` installed and logged in. Optional `AGENTOS_KIRO_MODEL` (see `kiro-cli chat --list-models`) |
| OpenAI-compatible endpoint (e.g. the Ericsson gateway) | `AGENTOS_LLM_BACKEND=endpoint`, `AGENTOS_LLM_ENDPOINT_URL`, `AGENTOS_LLM_ENDPOINT_API_KEY`, optional `AGENTOS_LLM_ENDPOINT_MODEL` |
| Your own API keys (default) | `ANTHROPIC_API_KEY` (planner agents) and `DEEPSEEK_API_KEY` (worker agents) |

```bash
AGENTOS_LLM_BACKEND=kiro AGENTOS_KIRO_MODEL=claude-sonnet-5.5 python -m agentos.api.server
```

## Run with Docker

```bash
docker run -d --name agentos -p 3000:3000 -v agentos-data:/data \
  -e AGENTOS_LLM_BACKEND=endpoint \
  -e AGENTOS_LLM_ENDPOINT_URL=https://<gateway> \
  -e AGENTOS_LLM_ENDPOINT_API_KEY=<key> \
  ghcr.io/lokeshyadav559/agentos:latest

docker logs agentos                     # shows the operator token
```

The Kiro backend doesn't work inside the image; use it with a local run.

To give agents their shell sandbox in Docker, let AgentOS start sibling
containers: mount the Docker socket and keep the data folder at the same path
inside and outside (sandbox containers mount it from the host):

```bash
docker run -d --name agentos -p 3000:3000 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  --group-add $(stat -c %g /var/run/docker.sock) \
  -v /srv/agentos:/srv/agentos -e AGENTOS_DATA_DIR=/srv/agentos \
  ghcr.io/lokeshyadav559/agentos:latest
```

Access to the Docker socket is root-level access to the host: only do this on
a machine you trust AgentOS with. `/srv/agentos` must be writable by uid 10001.

## Agent sandboxes

Agents with the `shell` connection (default, senior-dev,
implementation-plan-executioner, diagnostic) get a throwaway sandbox per
session. They can install packages, build, run tests and use git there. Each
granted repo is mounted at its path, read-only for `git-read`. The sandbox and
everything outside git-write repos is deleted when the session ends. Git
credentials and metadata never enter the sandbox; AgentOS commits and pushes.

| Setting | Default | |
|---|---|---|
| `AGENTOS_SANDBOX` | `auto` | `docker`, `bwrap` (Linux bubblewrap, lighter), `off`; `auto` picks the first that works |
| `AGENTOS_SANDBOX_IMAGE` | `ghcr.io/lokeshyadav559/agentos-sandbox:latest` | image for docker sandboxes (`sandbox/Dockerfile`) |
| `AGENTOS_DOCKER` | `docker` | docker command, e.g. `podman` |
| `AGENTOS_SANDBOX_CPUS` / `_MEMORY` / `_TIMEOUT` | `2` / `4g` / `600` | per session; timeout is seconds per command |

Network follows the agent's environment: `open` has internet, `limited` has
none. Secrets listed in the environment's env names are injected into the
sandbox. Docker sandboxes run as your uid with no capabilities, a read-only
system and CPU / memory / process limits; bwrap sandboxes only have timeouts.

## Use it

In the UI: create a project, then add tasks (pick an agent), goals, triggers
and automations. Check progress on the Sessions and Activity pages, and answer
agents in the Inbox.

From the terminal:

```bash
export AGENTOS_URL=http://127.0.0.1:3000 AGENTOS_TOKEN=<operator token>
agentos project create acme
agentos task create acme --name "Add dark mode" --agent default --desc "..."
agentos goal create acme --title "Ship search" --spec-file spec.md --cap 20
agentos pull acme -o agentos.yml        # project config as YAML
agentos push acme agentos.yml           # apply edited YAML
agentos help
```

Agents edit repos you grant them. Their changes are pushed to a branch per
task or goal (`agentos/task-<id>`, `agentos/goal-<id>`) for you to review and merge.

### Jira and GitLab issues

Connect once on the **Connections** page (URL + token), then use **Import
issue** on the Tasks page, or the CLI. Give it `PROJ-123`, an issue URL, or
`group/project#12`; it becomes a task (starts right away) or a goal.

- GitLab issues bring their repo: it's added and the agent gets write access.
  For Jira, pick the repo the agent may change.
- When the work ends, the agent's summary is posted to the issue. GitLab also
  gets a merge request from the work branch (`Closes #12`).
- Tokens: Jira Server / Data Center personal access token (Jira Cloud: email +
  API token); GitLab personal access token with the `api` scope.

```bash
AGENTOS_CONNECT_TOKEN=<token> agentos connect acme jira --url https://jira.example.com
AGENTOS_CONNECT_TOKEN=<token> agentos connect acme gitlab --url https://gitlab.example.com
agentos import acme PROJ-123 --repo my-service
agentos import acme https://gitlab.example.com/team/app/-/issues/12 --goal --cap 10
```

## Develop

```bash
pytest                                  # unit tests
python -m agentos.api.server            # backend on :3000
cd apps/web && pnpm dev                 # UI with hot reload on :5173 (proxies /api)
```

| Where | What |
|---|---|
| `agentos/api` | HTTP API, auth, server entry point |
| `agentos/services` | tasks, goals, sessions, scheduler, inbox, triggers |
| `agentos/runners` | LLM backends (Claude, OpenAI-compatible, Kiro) |
| `agentos/mcp` | tools agents can call |
| `agentos/prompts/prompts.py` | agent prompts and skills |
| `agentos/domain/defaults.py` | agents and templates every new project gets |
| `apps/web` | React web UI |

Existing projects pick up new default prompts and skills on the next server
start. Prompts you edited are left alone.

## Release

CI runs the tests and builds the UI on every push. A version tag publishes a
GitHub Release and the Docker image:

```bash
git tag -a v2.1.0 -m "AgentOS 2.1.0" && git push origin v2.1.0
```

Set the version in `agentos/__init__.py` first.

## Limitations

- Without Docker or bubblewrap on the server, agents have no shell: they
  write tests but can't run them.
- `limited` environments get no sandbox network at all; allowing specific
  hosts would need a filtering proxy.
- There is no GitHub integration yet (issues, PRs). Repo work goes through
  cloned repos.
