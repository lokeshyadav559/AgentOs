# AgentOS

Release bundle: the server and the web UI. Needs Python 3.12+ and git.

## Run

    pip install .
    python -m agentos.api.server

Run it from this folder so it finds the UI in `./web-dist` (or set
`AGENTOS_WEB_DIR`). Open http://127.0.0.1:3000 and log in with the operator
token printed at startup. Data goes to `./data` (`AGENTOS_DATA_DIR` changes it).

Set an LLM backend first, or tasks won't start:

- Kiro subscription: `AGENTOS_LLM_BACKEND=kiro`, with `kiro-cli` installed and logged in
- OpenAI-compatible endpoint: `AGENTOS_LLM_BACKEND=endpoint`, `AGENTOS_LLM_ENDPOINT_URL`, `AGENTOS_LLM_ENDPOINT_API_KEY`
- Your own keys (default): `ANTHROPIC_API_KEY` and `DEEPSEEK_API_KEY`

Agents run commands in a throwaway sandbox per session when Docker or
bubblewrap is available (`AGENTOS_SANDBOX=auto`); see the README.

## Docker

    docker run -d --name agentos -p 3000:3000 -v agentos-data:/data \
      ghcr.io/lokeshyadav559/agentos:latest
    docker logs agentos                 # shows the operator token

## CLI

    export AGENTOS_URL=http://127.0.0.1:3000 AGENTOS_TOKEN=<operator token>
    agentos help

## Upgrading from the old TypeScript version

Point `AGENTOS_DATA_DIR` at the old data folder. It works as-is, and default
prompts and skills are upgraded on start.
