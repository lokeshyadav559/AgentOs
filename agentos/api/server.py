from __future__ import annotations
"""
AgentOS server entry point. Port of src/api/server.ts.
Boots the FastAPI app, initialises the DB, starts the scheduler.
"""
import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from agentos.config import load_config
from agentos.db.client import create_tables, init_engine


def _print_banner(config) -> None:
    import os
    host = "127.0.0.1" if config.host in ("0.0.0.0", "::") else config.host
    print("\nAgentOS control plane")
    print(f"  URL:      http://{host}:{config.port}")
    if os.environ.get("AGENTOS_OPERATOR_TOKEN"):
        print("  Token:    (from AGENTOS_OPERATOR_TOKEN)")
    else:
        print(f"  Token:    {config.operator_token}  (also in {Path(config.data_dir) / 'operator-token.key'})")
    print(f"  Data dir: {config.data_dir}")
    backend = config.llm_backend
    if backend == "kiro":
        note = f"kiro-cli headless{f' ({config.kiro_model})' if config.kiro_model else ''}"
    elif backend == "endpoint":
        note = ("OpenAI-compatible endpoint" if config.llm_endpoint_url and config.llm_endpoint_api_key
                else "endpoint NOT configured — set AGENTOS_LLM_ENDPOINT_URL / _API_KEY")
    else:
        keys = [n for n, k in (("claude", config.anthropic_api_key), ("deepseek", config.deepseek_api_key)) if k]
        note = "BYOK: " + (", ".join(keys) if keys else
                           "none — sessions fail until ANTHROPIC_API_KEY or DEEPSEEK_API_KEY is set")
    print(f"  LLM:      {note}")
    print()


def build_app() -> FastAPI:
    config = load_config()
    services_holder: dict = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_engine(config.db_path)
        await create_tables()

        # Existing projects pick up new default prompts/skills (untouched defaults only).
        from agentos.db.migrate import run as upgrade_catalog
        stats = await asyncio.to_thread(upgrade_catalog, config.db_path)
        if any(stats.values()):
            print(f"AgentOS catalog upgraded: {stats}")

        from agentos.services.registry import build_services
        svc = await build_services(config)
        services_holder["svc"] = svc

        await svc.sessions.recover_orphans()
        _print_banner(config)
        svc.scheduler.start()
        yield
        svc.scheduler.stop()
        await svc.sessions.shutdown()

    from agentos.api.app import create_app
    app = create_app(services_holder)
    app.router.lifespan_context = lifespan
    return app


def main() -> None:
    config = load_config()
    app = build_app()
    # Long-lived requests (an agent blocked in inbox.ask over /mcp, SSE live
    # viewers) never close on their own; without a cap SIGTERM waits forever and
    # the lifespan shutdown (which fails in-flight sessions) never runs.
    uvicorn.run(app, host=config.host, port=config.port, log_level="info", timeout_graceful_shutdown=5)


if __name__ == "__main__":
    main()
