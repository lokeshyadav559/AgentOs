"""
Self-check for stuck_detection.py and context_management.py
(arXiv:2609.20804 harness-hardening additions to the DeepSeek runner).

Run directly: python tests/harness_hardening_selfcheck.py
"""
from agentos.runners.stuck_detection import StuckDetector
from agentos.runners.context_management import (
    elide_stale_tool_results,
    estimate_tokens,
    estimate_messages_tokens,
)

# --- StuckDetector ---

d = StuckDetector()
last_reminder = None
stopped = False
for _ in range(10):
    r = d.record("bash", {"command": "ls"}, False)
    if r.reminder:
        last_reminder = r.reminder
    if r.should_stop:
        stopped = True
assert last_reminder, "expected a reminder after 5 identical non-failing calls"
assert not stopped, "non-failing repeats should not hard-stop"

d = StuckDetector()
stopped = False
stop_at = -1
for i in range(10):
    r = d.record("bash", {"command": "false"}, True)
    if r.should_stop:
        stopped = True
        stop_at = i
        break
assert stopped, "identical failing streak must eventually hard-stop"
assert stop_at == 7, "should stop on the 8th identical failing call (index 7)"

d = StuckDetector()
d.record("bash", {"command": "a"}, True)
d.record("bash", {"command": "a"}, True)
r = d.record("bash", {"command": "b"}, True)  # different args resets streak
assert r.should_stop is False, "different args must reset the streak"

# --- context_management ---

assert estimate_tokens(None) == 0
assert estimate_tokens("abcd") == 1
assert estimate_tokens("a" * 400) == 100

messages = [
    {"role": "user", "content": "task"},
    {"role": "tool", "content": "x" * 1000, "tool_call_id": "1"},
    {"role": "tool", "content": "y" * 1000, "tool_call_id": "2"},
]
# Below budget: no elision.
untouched = elide_stale_tool_results(messages, soft_budget_tokens=1_000_000)
assert untouched is messages, "below budget must return the same list reference"

# Above budget: middle tool results get stubbed, preamble/recent spared.
elided = elide_stale_tool_results(messages, soft_budget_tokens=1, keep_recent_turns=0)
assert elided is not messages
assert elided[0]["content"] == "task", "first user turn must stay verbatim"
assert elided[1]["content"].startswith("[tool output elided"), "large stale tool result must be stubbed"
assert elided[2]["content"].startswith("[tool output elided"), "large stale tool result must be stubbed"

# Recent window is preserved verbatim even above budget.
keeps_recent = elide_stale_tool_results(messages, soft_budget_tokens=1, keep_recent_turns=1)
assert keeps_recent[2]["content"] == "y" * 1000, "most recent turn must stay verbatim"

# Idempotent: re-eliding an already-stubbed message is a no-op.
twice = elide_stale_tool_results(elided, soft_budget_tokens=1, keep_recent_turns=0)
assert twice[1]["content"] == elided[1]["content"]

assert estimate_messages_tokens([{"content": "a" * 40}]) == 10

print("harness-hardening self-check: OK")
