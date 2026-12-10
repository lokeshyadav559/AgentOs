"""
Runner routing. Port of src/runners/routing.ts.
Model-driven: deepseek-* → DeepSeekRunner, else → CloudClaudeRunner.
Raises RunnerUnavailableError when the required API key is absent — there
is no simulated/stand-in fallback.
"""
from __future__ import annotations

from agentos.runners.models import is_deepseek_model


def choose_runner(
    *,
    agent_preference: str,
    goal_preference: str | None = None,
    cloud_busy: bool = False,
    model: str,
    anthropic_api_key: str | None = None,
    deepseek_api_key: str | None = None,
    deepseek_base_url: str = "https://api.deepseek.com",
    local_mode: str = "inprocess",
    backend: str = "api",
    endpoint_url: str | None = None,
    endpoint_api_key: str | None = None,
    endpoint_model: str | None = None,
    kiro_cli: str = "kiro-cli",
    kiro_model: str | None = None,
    kiro_usd_per_credit: float | None = None,
    public_url: str = "http://127.0.0.1:3000",
    local_enabled: bool = True,
) -> dict:
    """
    Returns {"kind": RunnerKind, "runner": Runner, "note": str}.
    Raises RunnerUnavailableError if no real runner can be provisioned —
    there is no simulated/stand-in fallback.

    `backend` picks the LLM source for the whole deployment:
      api      — BYOK, routed by model name (deepseek-* → DeepSeek, else Claude)
      endpoint — OpenAI-compatible endpoint (e.g. Ericsson-provided gateway)
      kiro     — local kiro-cli headless, on the developer's Kiro subscription

    The local runner (§16) is a kiro-cli on this machine: used when the agent or
    goal asks for `local`, and preferred for `inherit` agents while the cloud is
    marked busy.
    """
    import shutil

    from agentos.runners.base import RunnerUnavailableError
    from agentos.runners.cloud import CloudClaudeRunner
    from agentos.runners.deepseek import DeepSeekRunner
    from agentos.runners.kiro import KiroRunner

    # On WSL only the Windows binary (kiro-cli.exe) may be on PATH.
    cli = shutil.which(kiro_cli) or (shutil.which("kiro-cli.exe") if kiro_cli == "kiro-cli" else None)

    def kiro(kind: str, note: str) -> dict:
        return {"kind": kind, "note": note,
                "runner": KiroRunner(cli=cli, mcp_url=f"{public_url.rstrip('/')}/mcp", model=kiro_model,
                                     usd_per_credit=kiro_usd_per_credit, kind=kind)}

    # Effective preference: goal overrides agent; "auto"/"inherit" → cloud
    effective = goal_preference if goal_preference in ("local", "cloud") else (
        agent_preference if agent_preference != "inherit" else "cloud"
    )
    busy_prefers_local = cloud_busy and agent_preference == "inherit" and goal_preference != "cloud"

    if effective == "local" or busy_prefers_local:
        if local_enabled and cli:
            return kiro("local", "cloud busy → local kiro-cli" if busy_prefers_local and effective != "local"
                        else "routed local (kiro-cli)")
        if effective == "local":
            raise RunnerUnavailableError(
                "local runner requested but unavailable "
                + ("(AGENTOS_LOCAL_RUNNER=0)" if not local_enabled else f'("{kiro_cli}" is not on PATH)'))

    if backend == "kiro":
        if not cli:
            raise RunnerUnavailableError(
                f'LLM backend "kiro" selected but "{kiro_cli}" is not on PATH '
                "(install Kiro CLI and run `kiro-cli login`)"
            )
        return kiro("kiro", "routed kiro-cli headless (developer subscription)")

    if backend == "endpoint":
        if not (endpoint_url and endpoint_api_key):
            raise RunnerUnavailableError(
                'LLM backend "endpoint" selected but AGENTOS_LLM_ENDPOINT_URL / '
                "AGENTOS_LLM_ENDPOINT_API_KEY are not set"
            )
        return {
            "kind": "endpoint",
            "runner": DeepSeekRunner(api_key=endpoint_api_key, base_url=endpoint_url,
                                     kind="endpoint", model=endpoint_model),
            "note": "routed OpenAI-compatible endpoint",
        }

    if backend != "api":
        raise RunnerUnavailableError(
            f'unknown LLM backend "{backend}" (expected api, endpoint or kiro)'
        )

    if is_deepseek_model(model):
        if deepseek_api_key:
            return {
                "kind": "deepseek",
                "runner": DeepSeekRunner(api_key=deepseek_api_key, base_url=deepseek_base_url),
                "note": "routed deepseek (BYOK)",
            }
        raise RunnerUnavailableError(
            f'deepseek model "{model}" requested but DEEPSEEK_API_KEY is not set'
        )

    if anthropic_api_key:
        return {
            "kind": "cloud",
            "runner": CloudClaudeRunner(api_key=anthropic_api_key),
            "note": "routed cloud (Claude)",
        }
    raise RunnerUnavailableError(
        f'claude model "{model}" requested but ANTHROPIC_API_KEY is not set'
    )
