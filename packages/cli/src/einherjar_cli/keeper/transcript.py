"""What was said in one session, read from the file in which Claude Code keeps it.

The file only grows, so the number of a thing in it never changes, however often it is read.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

USER, OTHER, AGENT, TOOL = "user", "other", "agent", "tool"
#: How the first words of the user, of the agent after them, and the request for a note begin. The
#: rest of these lines has changed between versions, and old sessions are read too.
_USER_SPEAKS = "[The user speaks to you directly now"
_CALLER_SPEAKS = "[The agent who started you speaks to you again"
_NOTE_ASKED = "[The user has left the conversation with you.]"
#: A hint of the keeper's below their words.
_HINT = re.compile(r"\n\n\[Only if they ask you to bring them back: [^\]]*\]$")
#: Sent by the keeper itself, without a word about who speaks.
_WRAP_UP = "Wrap up now, because "
_SPOKEN = "[spoken] "
#: What Claude Code itself puts between the messages.
_NOT_SAID = ("<task-notification>", "<local-command-caveat>", "<ide_", "<bash-", "[Request inter")
_COMMAND = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_ARGUMENTS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_COMMAND_SAYS = re.compile(r"\s*<local-command-stdout>(.*?)</local-command-stdout>", re.DOTALL)
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


def _user_only(found: re.Match) -> str:
    """curl's name:password without the password."""
    quote = '"' if found[2] else "'" if found[3] else ""
    return f"{found[1]}{quote}{found[2] or found[3] or found[4]}{_HIDDEN}"


#: A value with such a name is never shown. As in Joro's voice.
_NAMES = (
    r"passw|passphrase|secret|token|api[-_ ]?key|private[-_ ]?key|credential|authorization|cookie"
)
_NAMED = re.compile(_NAMES, re.IGNORECASE)
_HIDDEN = "[hidden]"
_VALUE = r"""("[^"]*"|'[^']*'|[^\s"'&;|]+)"""
_IN_TEXT = (
    # name=value, name: value and --name value, with the rest of the name around it
    (
        re.compile(
            rf"([\w-]*(?:{_NAMES})[\w-]*[\"']?\s*(?:=|:)\s*)(?:(?:Bearer|Basic)\s+)?{_VALUE}", re.I
        ),
        rf"\1{_HIDDEN}",
    ),
    (re.compile(rf"(--?[\w-]*(?:{_NAMES})[\w-]*\s+){_VALUE}", re.I), rf"\1{_HIDDEN}"),
    (re.compile(r"\b(Bearer|Basic)\s+[\w.~+/=-]{8,}", re.I), rf"\1 {_HIDDEN}"),
    # What a few programs take without a name for it.
    (
        re.compile(
            r"(\bcurl\b[^\n|;&]*?\s(?:-[a-z]*?u|--(?:proxy-)?user)(?:=|\s*))"
            r"""(?:"([^":]+:)[^"]*|'([^':]+:)[^']*|([^\s:"']+:)[^\s"']+)""",
            re.I,
        ),
        _user_only,
    ),
    (re.compile(rf"(\bsshpass\s+-p\s*){_VALUE}"), rf"\1{_HIDDEN}"),
    (re.compile(rf"(\b(?:mysql\w*|mariadb)\b[^\n|;&]*?\s-p){_VALUE}"), rf"\1{_HIDDEN}"),
    (re.compile(r"(\w+://[^\s:/@]*:)[^\s@/]+@"), rf"\1{_HIDDEN}@"),
    (
        re.compile(
            r"\b(sk-[\w-]{16,}|gh[pousr]_\w{16,}|github_pat_\w{16,}|xox[a-z]-[\w-]{10,}"
            r"|AKIA[A-Z0-9]{16}|AIza[\w-]{30,}|eyJ[\w-]{8,}\.[\w-]+\.[\w-]+)"
        ),
        _HIDDEN,
    ),
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*-----|\Z)", re.DOTALL),
        _HIDDEN,
    ),
)
#: The most of what a tool was given.
_CALL_MOST = 2000


class NoTranscript(RuntimeError):
    """Claude Code has no transcript of this session."""


def file_of(ref: str, home: Path | None = None) -> Path:
    home = home or Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    # The folder is named after where the session last ran, so every folder is looked at.
    found = sorted(home.glob(f"projects/*/{ref}.jsonl"), key=lambda path: path.stat().st_mtime)
    if not found:
        raise NoTranscript(f"Claude Code has no transcript of {ref}")
    return found[-1]


@dataclass(frozen=True)
class Said:
    who: str
    text: str
    #: The tool.
    name: str = ""
    is_spoken: bool = False
    #: Milliseconds since 1970.
    at: float | None = None
    number: int = 0


def masked(text: str) -> str:
    for pattern, instead in _IN_TEXT:
        text = pattern.sub(instead, text)
    return text


def call_text(given: object) -> str:
    """What a tool was given: the command if there is one, or all of it."""

    def hide(value: object, name: str = "") -> object:
        if isinstance(value, dict):
            return {key: hide(each, key) for key, each in value.items()}
        if isinstance(value, list):
            return [hide(each, name) for each in value]
        if isinstance(value, str):
            return _HIDDEN if _NAMED.search(name) else masked(value)
        return value

    command = given.get("command") if isinstance(given, dict) else None
    is_command = isinstance(command, str)
    text = masked(command) if is_command else json.dumps(hide(given or {}), ensure_ascii=False)
    left = len(text) - _CALL_MOST
    return text if left <= 0 else f"{text[:_CALL_MOST]} … and {left} characters more"


class Rows:
    """Takes the lines of a session in their order, and tells what was said in each."""

    def __init__(self, number: int = 0) -> None:
        self._number = number
        self._is_user = False
        self._is_note = False
        #: After a trim, what was kept is written again, with the times it had.
        self._again_until = ""

    def take(self, line: str) -> list[Said]:
        try:
            return self._take(json.loads(line))
        except Exception:  # noqa: BLE001 - the file is Claude Code's: an odd row costs only itself
            return []

    def _take(self, row: dict) -> list[Said]:
        time = row.get("timestamp") or ""
        if row.get("subtype") == "compact_boundary" and self._number and isinstance(time, str):
            self._again_until = time
        kind = row.get("type")
        if kind not in ("user", "assistant") or time and time <= self._again_until:
            return []
        if any(row.get(name) for name in ("isSidechain", "isMeta", "isCompactSummary")):
            return []
        content = (row.get("message") or {}).get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        found = []
        for block in blocks or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                found.append(self._user(block["text"]) if kind == "user" else self._agent(block))
            elif block.get("type") == "tool_use" and not self._is_note:
                found.append(Said(TOOL, call_text(block.get("input")), name=block["name"]))
        return [self._numbered(said, time) for said in found if said is not None]

    def _numbered(self, said: Said, time: str) -> Said:
        self._number += 1
        try:
            at = datetime.fromisoformat(time).timestamp() * 1000
        except ValueError:
            at = None
        return replace(said, number=self._number, at=at)

    def _agent(self, block: dict) -> Said | None:
        text = block["text"].strip()
        return Said(AGENT, text) if text and not self._is_note else None

    def _user(self, text: str) -> Said | None:
        if says := _COMMAND_SAYS.match(text):
            return Said(AGENT, says[1].strip()) if says[1].strip() else None
        text = _REMINDER.sub("", text).strip()
        if not text or text.startswith(_NOT_SAID):
            return None
        self._is_note = text.startswith(_NOTE_ASKED)
        if self._is_note:
            return None
        if command := _COMMAND.search(text):
            given = _ARGUMENTS.search(text)
            text = f"{command[1]} {given[1] if given else ''}".strip()
        for mark, is_user in ((_USER_SPEAKS, True), (_CALLER_SPEAKS, False)):
            if text.startswith(mark):
                self._is_user = is_user
                text = _HINT.sub("", text.partition("\n")[2]).strip()
        if not self._is_user or text.startswith(_WRAP_UP):
            return Said(OTHER, text)
        # Several of their messages can have gone in together.
        plain = text.removeprefix(_SPOKEN).replace(f"\n\n{_SPOKEN}", "\n\n")
        return Said(USER, plain, is_spoken=plain != text)


def _is_row(data: bytes) -> bool:
    try:
        return isinstance(json.loads(data), dict)
    except ValueError:
        return False


class Transcript:
    """The file of one session, read on from where it was left."""

    def __init__(self, ref: str, home: Path | None = None, number: int = 0) -> None:
        self.ref, self._home = ref, home
        self._rows = Rows(number)
        self._path: Path | None = None
        self._place = 0

    def new(self) -> list[Said]:
        """What was said since the last time. Without a file, nothing was."""
        try:
            self._path = self._path or file_of(self.ref, self._home)
            with self._path.open("rb") as file:
                file.seek(self._place)
                data = file.read()
        except (NoTranscript, OSError):
            return []
        end = data.rfind(b"\n") + 1
        # The last line can still be on its way.
        whole = data if _is_row(data[end:]) else data[:end]
        self._place += len(whole)
        lines = whole.decode("utf-8", errors="replace").split("\n")
        return [said for line in lines if line for said in self._rows.take(line)]
