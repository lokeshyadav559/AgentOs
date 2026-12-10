"""
Keeps long conversations inside the context window: once the transcript
passes a token budget, old tool results are replaced with short stubs.

ponytail: trimming is irreversible and tokens are estimated at 4 chars per
token. Upgrade path: use the provider's tokenizer, and store trimmed output
externally if agents start redoing work they lost.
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
