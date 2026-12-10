"""
Stuck detection — Fan et al., arXiv:2609.20804 §2.4.

A turn-based agent can spin, reissuing the same failing tool call until
it exhausts its step budget. The paper runs this as a fixed component in
every harness condition it studies: track streaks of identical
(name, args) tool calls, inject a one-time reminder once a streak gets
long, and hard-stop a streak of identical *failing* calls before it burns
the full turn budget.

Port of src/runners/stuck-detection.ts.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

REMINDER_STREAK = 5
FAILING_STOP_STREAK = 8


@dataclass
class StuckCallResult:
    """A one-time reminder to inject as the tool result when a streak is
    long enough, and whether an identical-failing streak should end the
    session early."""
    reminder: str | None
    should_stop: bool


class StuckDetector:
    def __init__(self) -> None:
        self._last_key: str | None = None
        self._streak = 0
        self._failing_streak = 0
        self._reminded = False

    def record(self, name: str, args: object, failed: bool) -> StuckCallResult:
        """Record one tool call outcome and decide whether to intervene."""
        key = f"{name}:{json.dumps(args, sort_keys=True)}"
        if key == self._last_key:
            self._streak += 1
            self._failing_streak = self._failing_streak + 1 if failed else 0
        else:
            self._last_key = key
            self._streak = 1
            self._failing_streak = 1 if failed else 0
            self._reminded = False

        if self._failing_streak >= FAILING_STOP_STREAK:
            return StuckCallResult(reminder=None, should_stop=True)

        if self._streak >= REMINDER_STREAK and not self._reminded:
            self._reminded = True
            if failed:
                reminder = (
                    f"You have called `{name}` with the SAME arguments {self._streak} times "
                    "and it keeps failing the same way. Repeating it will NOT work. STOP — "
                    "read the actual error, then try a DIFFERENT command, inspect more "
                    "context, or step back and reconsider your plan. Do NOT issue the same "
                    "call again."
                )
            else:
                reminder = (
                    f"You have called `{name}` with the SAME arguments {self._streak} times. "
                    "You're not making progress — you already have this result. Move on to "
                    "the next concrete step instead of repeating it."
                )
            return StuckCallResult(reminder=reminder, should_stop=False)

        return StuckCallResult(reminder=None, should_stop=False)
