"""Between Claude Code's own judgement and whoever answers a worker's questions.

In its ``auto`` mode Claude Code refuses by itself what it takes for dangerous, and nobody hears of
it. It tells its hooks, though, and it waits for their answer. So a refusal becomes a question like
any other. Claude Code takes no yes there; it only lets the worker try again. The answer is kept
until then, and it holds for exactly that call, once.

The same hooks see each call before it runs. A command that runs a script file is looked at first,
see ``scripts.py``, because Claude Code judges only what stands in the command.

Hooks reach the keeper over Claude's own output and input. Nothing is written into any settings.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from einherjar_cli.keeper.asking import whole_text
from einherjar_cli.keeper.scripts import Look

BEFORE, REFUSED = "before", "refused"
#: Seconds. A look at a script ends long before. A question may stay open as long as the worker.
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

    def __init__(self, look: Look | None = None) -> None:
        """Without a ``look`` nobody reads the scripts that a command runs."""
        #: By the agent within Claude, empty for Claude itself, and all that the call would do.
        self._answers: dict[tuple[str, str], Answer] = {}

        self._look = look

    def doubt(self, tool: str, given: dict, folder: str) -> str:
        """Why somebody should be asked before this call. It can take a while. Empty: no reason."""
        if self._look is None:
            return ""
        try:
            found = self._look.finds(tool, given, folder)
            return self._look.doubt(given, found) if found else ""
        except Exception as exc:  # noqa: BLE001 - whatever failed, nobody has looked
            return f"The script files could not be looked at: {str(exc) or type(exc).__name__}"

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
