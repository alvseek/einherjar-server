"""A question for permission in words: everything that a yes allows, and nothing left out.

Each line of a text that comes from the call has a sign before it, so that no text can pass itself
off as another part of the question.
"""

from __future__ import annotations

import json

#: The parts of a change of a file that are texts, and the sign before each of their lines.
_TEXTS = {"old_string": "-", "new_string": "+", "content": "+", "new_source": "+"}
_SHELLS = ("Bash", "PowerShell")
#: What the call is about stands first, after the tool's name.
_FIRST = ("command", "file_path", "notebook_path", "url", "path")
#: The most that a terminal shows of a question. An agent reads it there, and pays for it.
_MOST = 3000


def whole_text(tool: str, given: dict) -> str:
    """The tool with all its arguments."""
    left = dict(given)
    first = next((name for name in _FIRST if isinstance(left.get(name), str)), None)
    subject = left.pop(first) if first else ""
    if tool in _SHELLS:
        left.pop("description", None)  # Claude's own words about the command. They allow nothing.
        options = ", ".join(f"{name}: {_value(value)}" for name, value in left.items())
        return f"{tool}{f' ({options})' if options else ''}: {subject}"
    lines = [f"{tool}: {_value(subject)}" if first else f"{tool}:"]
    for name in [*(name for name in _TEXTS if name in left), *(n for n in left if n not in _TEXTS)]:
        value, sign = left[name], _TEXTS.get(name)
        if sign and isinstance(value, str):
            lines += [f"{sign}{line}" for line in value.split("\n")]
        elif isinstance(value, str) and "\n" in value:
            lines += [f"{name}:", *(f"| {line}" for line in value.split("\n"))]
        else:
            lines.append(f"{name}: {_value(value)}")
    return "\n".join(lines)


def _value(value: object) -> str:
    if isinstance(value, str) and "\n" not in value:
        return value
    return json.dumps(value, ensure_ascii=False)


def also_allowed(offers: tuple[dict, ...]) -> list[str]:
    """What a yes allows beyond this one call, until the worker is closed. Folders are not here."""
    found = []
    for offer in offers:
        if offer.get("type") == "addDirectories":
            continue
        rules = [
            f"{rule.get('toolName', '')}({rule['ruleContent']})"
            if rule.get("ruleContent")
            else rule.get("toolName", "")
            for rule in offer.get("rules") or ()
        ]
        if offer.get("type") in ("addRules", "replaceRules") and rules:
            found.append(f"{offer.get('behavior', 'allow')} {', '.join(rules)}")
        else:
            found.append(json.dumps(offer, ensure_ascii=False))
    return found


def for_terminal(text: str, ref: str, is_whole: bool) -> str:
    """Further lines are set in, so that none looks like a line of ours."""
    shown, missing = text, 0
    if not is_whole and len(text) > _MOST:
        shown, missing = text[:_MOST], len(text) - _MOST
    # What cannot be seen would otherwise hide a part of it, such as a return to the line's start.
    shown = "".join(
        sign if sign.isprintable() or sign in "\n\t" else sign.encode("unicode_escape").decode()
        for sign in shown
    )
    shown = shown.replace("\n", "\n            ")
    if missing:
        shown += (
            f"\nmissing:    {missing:,} more characters. Read them before you say yes: "
            f"einherjar wait {ref} --whole"
        )
    return shown
