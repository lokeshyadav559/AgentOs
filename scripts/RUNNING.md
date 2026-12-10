# AgentOS

Runnable bundle (Python server + PWA web UI). Requires Python 3.12+ and git.

## Run

    pip install --no-cache-dir .
    AGENTOS_DATA_DIR=./data python -m agentos.api.server

The server serves the bundled UI from `./web-dist` (run it from this folder,
or set `AGENTOS_WEB_DIR`). Open http://127.0.0.1:3000 and log in with the
operator token printed at boot (or set AGENTOS_OPERATOR_TOKEN beforehand).

Pick an LLM backend before creating tasks or goals (`AGENTOS_LLM_BACKEND`):

- `api` (default): ANTHROPIC_API_KEY (Claude) and/or DEEPSEEK_API_KEY (DeepSeek BYOK)
- `endpoint`: AGENTOS_LLM_ENDPOINT_URL + AGENTOS_LLM_ENDPOINT_API_KEY (OpenAI-compatible, e.g. the Ericsson endpoint)
- `kiro`: a logged-in `kiro-cli` on PATH (your Kiro subscription)

Without a usable backend a session fails immediately with a clear error
instead of appearing to succeed.

## Or run with Docker

    docker run -d --name agentos -p 3000:3000 \
      -v agentos-data:/data \
      ghcr.io/<owner>/agentos:latest
    docker logs agentos   # operator token printed at boot

## CLI

    export AGENTOS_URL=http://127.0.0.1:3000 AGENTOS_TOKEN=<operator token>
    agentos help

## Upgrading from the TypeScript version

Point AGENTOS_DATA_DIR at the old data directory; it works as-is. Optional,
idempotent data migrations (back up agentos.db first):

    python -m agentos.db.migrate prompts    # refresh old seeded prompt text
    python -m agentos.db.migrate deepseek   # grok-4.6 workers → deepseek-chat
