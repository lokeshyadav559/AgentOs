"""
Context management, tier T1 (elision) — Fan et al., arXiv:2609.20804.

The paper's T0 (no management) terminates a trajectory the moment it
outgrows the context window; across their sweep this is the dominant
failure mode at tight budgets (up to ~79% of SWE-Bench runs at 32k).
T1 — replacing stale tool-result bodies with short stubs once the
transcript crosses a soft token threshold — ties the fancier tiers (T2
recall, T3 summarization, T4 staged) on accuracy while adding no extra
model calls or retrieval machinery.

ponytail: elision here is irreversible (no recall_event/M2) and token
counts are a 4-chars-per-token estimate, not a real tokenizer. Ceiling:
elided tool output cannot be recovered mid-session and the budget trip
point can be off by a model's actual tokenization. Upgrade path: swap
`estimate_tokens` for the provider's tokenizer, and add external storage
(T2) if trajectories show the model re-doing work because it elided
something it needed.

Port of src/runners/context-management.ts.
"""
from __future__ import annotations

ELISION_STUB_MIN_CHARS = 400


def estimate_tokens(text: str | None) -> int:
    """~4 chars/token, the standard cheap estimate absent a real tokenizer."""
    if not text:
        return 0
    return -(-len(text) // 4)  # ceil division


def estimate_messages_tokens(messages: list[dict]) -> int:
    return sum(estimate_tokens(m.get("content")) for m in messages)


def _stub(original: str) -> str:
    lines = original.count("\n") + 1
    return f"[tool output elided: {lines} lines / {len(original)} chars — re-run the tool call to see it again]"


def elide_stale_tool_results(
    messages: list[dict],
    *,
    soft_budget_tokens: int,
    keep_recent_turns: int = 6,
) -> list[dict]:
    """
    Elide stale tool-result bodies once the transcript exceeds
    `soft_budget_tokens`. The system prompt, the first user turn, and the
    most recent `keep_recent_turns` turns stay verbatim; only tool results
    in the middle region are stubbed, and only if they're already past
    ELISION_STUB_MIN_CHARS (eliding a one-line result wastes a stub).
    Does not mutate the input; returns a new list (or the same list
    reference if under budget).
    """
    if estimate_messages_tokens(messages) < soft_budget_tokens:
        return messages

    preamble_end = 2 if messages and messages[0].get("role") == "system" else 1
    recent_start = max(preamble_end, len(messages) - keep_recent_turns)

    out = []
    for i, m in enumerate(messages):
        content = m.get("content")
        if (
            preamble_end <= i < recent_start
            and m.get("role") == "tool"
            and content
            and len(content) >= ELISION_STUB_MIN_CHARS
            and not content.startswith("[tool output elided")
        ):
            out.append({**m, "content": _stub(content)})
        else:
            out.append(m)
    return out
