"""Between Claude Code's own judgement and whoever answers a worker's questions.

In its ``auto`` mode Claude Code refuses by itself what it takes for dangerous, and nobody hears of
it. It tells its hooks, though, and it waits for their answer. So a refusal becomes a question like
any other. Claude Code takes no yes there; it only lets the worker try again. The answer is kept
until then, and it holds for exactly that call, once.

Hooks reach the keeper over Claude's own output and input. Nothing is written into any settings.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from einherjar_cli.keeper.asking import whole_text

BEFORE, REFUSED = "before", "refused"
#: Seconds. A question may stay open as long as the worker.
_BEFORE_SECONDS, _REFUSED_SECONDS = 300, 30 * 86400
_NO_RULE = re.compile(r"\s*\[No rule named\].*", re.DOTALL)
_STOPPED = "Claude Code's own check stopped this"


def _hook(name: str, seconds: int) -> list[dict]:
    return [{"matcher": None, "hookCallbackIds": [name], "timeout": seconds}]


#: What Claude Code is asked for when it starts.
INITIALIZE = {
    "subtype": "initialize",
    "hooks": {
        "PreToolUse": _hook(BEFORE, _BEFORE_SECONDS),
        "PermissionDenied": _hook(REFUSED, _REFUSED_SECONDS),
    },
}

#: The refused call may be tried once more.
TRY_AGAIN = {"hookSpecificOutput": {"hookEventName": "PermissionDenied", "retry": True}}


def decision(what: str, reason: str) -> dict:
    """What a hook says before a call: ``allow``, ``deny`` or ``ask``."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": what,
            "permissionDecisionReason": reason,
        }
    }


def why_refused(reason: str) -> str:
    """Claude Code's reason, or that it named none."""
    named = _NO_RULE.sub("", reason or "").strip()
    return f"{_STOPPED}: {named}" if named else f"{_STOPPED}, and named no rule"


@dataclass(frozen=True)
class Answer:
    is_yes: bool
    reason: str = ""


class Gate:
    """The answers that wait for a second try. Belongs to whoever holds one Claude."""

    def __init__(self) -> None:
        #: By the agent within Claude, empty for Claude itself, and all that the call would do.
        self._answers: dict[tuple[str, str], Answer] = {}

    def keep(self, agent: str, tool: str, given: dict, answer: Answer) -> None:
        self._answers[agent, whole_text(tool, given)] = answer

    def take(self, agent: str, tool: str, given: dict) -> dict | None:
        """The answer to this call, when it was refused before and somebody has decided."""
        answer = self._answers.pop((agent, whole_text(tool, given)), None)
        if answer is None:
            return None
        if answer.is_yes:
            return decision("allow", "Whoever started you allowed this once.")
        return decision("deny", answer.reason)

    def forget(self, agent: str = "") -> None:
        """Its turn is over: what it did not try again is not allowed any more."""
        self._answers = {key: answer for key, answer in self._answers.items() if key[0] != agent}
