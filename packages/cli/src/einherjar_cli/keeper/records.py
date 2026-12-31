"""What is known on this machine about its workers.

``open/<keeper id>.json`` exists while a worker is open; only its keeper writes it. The tray, the
listing and every command read it. ``known/<session ref>.json`` outlives the worker, so that the
next message can open it the same way.
"""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import suppress
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from einherjar_cli.state.paths import config_dir

#: How a worker was started. Only an ``ask`` worker is an agent that may save memories.
KINDS = ("ask", "spawn", "shared")

#: From here on people are told for how long a working worker has been silent. Of about 8,300 pauses
#: in 231 worker sessions, 15 were longer than 2 minutes and 2 longer than 5 (2026-12-30).
SILENT_MINUTES = 5


@dataclass(frozen=True)
class OpenWorker:
    keeper: str
    pid: int
    birth: int
    key: str
    session_ref: str
    folder: str
    kind: str
    task: str = ""
    #: ``working``, ``waiting``, ``asking`` or ``closing``.
    state: str = "waiting"
    #: What it asks, for a person: ``id``, ``text``, ``reason``, and how many ``more`` wait.
    question: dict | None = None
    #: The agent brought this question to the user.
    with_user: bool = False
    unsaved: bool = False
    #: It was allowed more than it started with.
    has_extra: bool = False
    last_work: float = 0.0
    #: When its session was first opened.
    opened: float = 0.0
    #: An agent has worked since its project was last wrapped up: committed and pushed.
    unwrapped: bool = False
    #: What was not committed or pushed in its folder when it closed, whoever made it.
    left: str = ""
    #: When the keeper last saw it work: words, or the start or end of a tool call. 0: not known,
    #: because an older keeper wrote this.
    last_sign: float = 0.0
    #: The tool calls that have begun and not ended, in short.
    unfinished: tuple[str, ...] = ()
    #: The fleet agent it is, such as ``software-architect``. ``None``: it is none, or an older
    #: client opened it and did not write it down.
    agent: str | None = None
    #: Only Claude Code workers stay open, so a file without it says the same.
    platform: str = "claude"
    #: The user talks to it now, through another program.
    is_joined: bool = False
    #: The last words it got were the user's own.
    user_spoke: bool = False
    #: The session of the one agent that gave it all its tasks. Empty: more than one did, or it is
    #: not known. ``None``: it had no task yet.
    caller: str | None = ""

    def silent_minutes(self, now: float) -> int | None:
        """For how long nothing was seen of it. ``None``: it does not work, or it is not known."""
        if self.state != "working" or self.last_sign <= 0:
            return None
        return max(int((now - self.last_sign) / 60), 0)

    def silence(self, now: float) -> str:
        """The same for a person, such as ``silent for 54 min``. Empty while it is not long."""
        minutes = self.silent_minutes(now) or 0
        return f"silent for {minutes} min" if minutes >= SILENT_MINUTES else ""


@dataclass(frozen=True)
class KnownWorker:
    session_ref: str
    folder: str
    kind: str
    task: str = ""
    unsaved: bool = False
    model: str | None = None
    effort: str | None = None
    last_work: float = 0.0
    #: When its session was first opened.
    opened: float = 0.0
    #: An agent has worked since its project was last wrapped up: committed and pushed.
    unwrapped: bool = False
    #: What was not committed or pushed in its folder when it closed, whoever made it.
    left: str = ""
    agent: str | None = None
    platform: str = "claude"
    user_spoke: bool = False
    #: The session of the one agent that gave it all its tasks. Empty: more than one did, or it is
    #: not known. ``None``: it had no task yet.
    caller: str | None = ""
    #: Where Claude Code keeps this conversation. Empty: an older client did not write it down.
    claude_home: str = ""


def open_dir() -> Path:
    return config_dir() / "open"


def known_dir() -> Path:
    return config_dir() / "known"


def _known(ref: str) -> Path:
    return known_dir() / f"{ref.lower()}.json"


def title(worker: OpenWorker | KnownWorker) -> str:
    """A worker for a person: its agent and its task, or the one of them that it has."""
    return ": ".join(filter(None, (worker.agent, worker.task))) or "(no title)"


def replace(path: Path, body: dict) -> None:
    """Replace a file in one step. Windows refuses that while a reader holds the old one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    if os.name != "nt":
        pending.chmod(0o600)
    for attempt in range(1, 11):
        try:
            pending.replace(path)
            return
        except PermissionError:
            if attempt == 10:
                raise
            time.sleep(0.02 * attempt)


def remove(path: Path) -> None:
    for _ in range(10):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.05)


def process_birth(pid: int) -> int | None:
    """When a running process started, which tells it from a later one with the same number."""
    if sys.platform == "win32":
        from einherjar_cli.tray.windows import process_birth as windows_birth

        return windows_birth(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    with suppress(OSError, IndexError, ValueError):
        # After the name in parentheses, which can hold spaces: the state, and as 20th the start.
        after_name = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
        # Z: it has ended, and its parent has not looked yet.
        return None if after_name[0] == "Z" else int(after_name[19])
    return 1


def _load(path: Path, shape: type):
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        names = {field.name for field in fields(shape)}
        return shape(**{name: value for name, value in body.items() if name in names})
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def write_open(worker: OpenWorker) -> None:
    replace(open_dir() / f"{worker.keeper}.json", asdict(worker))


def remove_open(keeper: str) -> None:
    remove(open_dir() / f"{keeper}.json")


def _load_open(path: Path) -> OpenWorker | None:
    """Windows can refuse to read a file at the moment it is replaced, and nobody may be missed."""
    for attempt in range(5):
        worker = _load(path, OpenWorker)
        if worker is not None or not path.exists():
            return worker
        time.sleep(0.01 * attempt)
    return None


def open_workers() -> list[OpenWorker]:
    """The open workers, the latest first. The file of a keeper that died is removed."""
    found = []
    for path in open_dir().glob("*.json"):
        worker = _load_open(path)
        if worker is None:
            continue
        if process_birth(worker.pid) != worker.birth:
            remove(path)
            continue
        found.append(worker)
    return sorted(found, key=lambda worker: worker.last_work, reverse=True)


def find_open(ref: str) -> OpenWorker | None:
    return next((w for w in open_workers() if w.session_ref.lower() == ref.lower()), None)


def write_known(worker: KnownWorker) -> None:
    replace(_known(worker.session_ref), asdict(worker))


def read_known(ref: str) -> KnownWorker | None:
    return _load(_known(ref), KnownWorker)


def known_workers() -> list[KnownWorker]:
    paths = known_dir().glob("*.json")
    found = [worker for path in paths if (worker := _load(path, KnownWorker)) is not None]
    return sorted(found, key=lambda worker: worker.last_work, reverse=True)
