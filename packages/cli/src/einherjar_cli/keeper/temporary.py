"""A folder of its own for each worker's temporary files.

A worker reads and writes there without asking, and another worker's folder is as foreign to it as
any other. It is kept as long as the session can be continued.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import time
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path

from einherjar_cli.keeper import records
from einherjar_cli.state.paths import local_dir

#: The start of a session ref that names its folder. A whole one would make long paths longer.
_NAME = 13
_FOLDER = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}")
#: Claude Code deletes a conversation after 30 days, unless it is told otherwise.
_KEEP_SECONDS = 30 * 86400


def _base() -> Path:
    return local_dir() / "temp"


def folder_of(ref: str) -> Path:
    return _base() / ref.lower()[:_NAME]


def environment(folder: Path) -> dict[str, str]:
    """What makes programs put their temporary files there."""
    return dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(folder))


def make(folder: str) -> None:
    Path(folder).mkdir(mode=0o700, parents=True, exist_ok=True)


def clean(claude_home: Path, now: float) -> None:
    """Remove the folders of sessions that nobody can continue any more.

    That is so when Claude Code has deleted the conversation. The 30 days on top protect a folder
    whose conversation has not begun yet, or is kept in another place.
    """
    if not (claude_home / "projects").is_dir() or not _base().is_dir():
        return
    in_use = {folder_of(worker.session_ref).name for worker in records.open_workers()}
    for folder in _base().iterdir():
        if not _FOLDER.fullmatch(folder.name) or folder.name in in_use:
            continue
        if now - _last_used(folder) < _KEEP_SECONDS:
            continue
        if not any(claude_home.glob(f"projects/*/{folder.name}*.jsonl")):
            _remove(folder)


def _last_used(folder: Path) -> float:
    paths = records.known_dir().glob(f"{folder.name}*.json")
    known = [worker for path in paths if (worker := records.read_known(path.stem))]
    return max([folder.lstat().st_mtime, *(worker.last_work for worker in known)])


def _remove(folder: Path) -> None:
    """What a link in it leads to is not touched. What is in use stays for the next time."""

    def make_writable(function, path, _) -> None:
        with suppress(OSError):
            os.chmod(path, stat.S_IWRITE)
            function(path)

    shutil.rmtree(folder, onexc=make_writable)


def sizes(refs: Iterable[str], seconds: float = 1) -> dict[str, int]:
    """The bytes in each session's folder. After ``seconds`` the rest is not counted any more."""
    deadline = time.monotonic() + seconds
    found = {}
    for ref in refs:
        if time.monotonic() > deadline:
            break
        if folder_of(ref).is_dir():
            found[ref] = _size(folder_of(ref), deadline)
    return found


def _size(folder: Path, deadline: float) -> int:
    total, folders = 0, [str(folder)]
    while folders and time.monotonic() < deadline:
        with suppress(OSError), os.scandir(folders.pop()) as entries:
            for entry in entries:
                if entry.is_symlink() or entry.is_junction():
                    continue
                if entry.is_dir():
                    folders.append(entry.path)
                else:
                    total += entry.stat().st_size
    return total
