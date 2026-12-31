"""A folder of its own for each worker's temporary files.

A worker reads and writes there without asking, and another worker's folder is as foreign to it as
any other. It is kept as long as the session can be continued.
"""

from __future__ import annotations

import os
import re
import shutil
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


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def make(folder: str) -> None:
    path = Path(folder)
    if _is_link(path):
        path.unlink()  # What it leads to is not the worker's own.
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def clean(now: float) -> None:
    """Remove the folders of sessions that nobody can continue any more.

    That is so when Claude Code has deleted the conversation, in the home where it kept it. Without
    a record of that home, or without the home itself, nobody can tell, and the folder stays. The 30
    days on top protect a folder whose conversation has not begun yet.
    """
    if not _base().is_dir():
        return
    in_use = {folder_of(worker.session_ref).name for worker in records.open_workers()}
    for folder in _base().iterdir():
        if not _FOLDER.fullmatch(folder.name) or folder.name in in_use:
            continue
        paths = records.known_dir().glob(f"{folder.name}*.json")
        known = [records.read_known(path.stem) for path in paths]
        if not known or not all(each and _is_gone(folder.name, each.claude_home) for each in known):
            continue
        last_used = max(folder.lstat().st_mtime, *(each.last_work for each in known))
        if now - last_used >= _KEEP_SECONDS:
            _remove(folder)


def _is_gone(name: str, claude_home: str) -> bool:
    """Whether Claude Code has deleted the conversation."""
    projects = Path(claude_home) / "projects"
    return bool(claude_home) and projects.is_dir() and not any(projects.glob(f"*/{name}*.jsonl"))


def _remove(folder: Path) -> None:
    """Nothing behind a link is touched, not even its rights. What is in use stays for next time."""
    if _is_link(folder):
        with suppress(OSError):
            folder.unlink()
        return

    def make_writable(function, path, _) -> None:
        # What is removed needs no rights of its own on Linux, but the folder that holds it does.
        with suppress(OSError):
            for each in (Path(path).parent, Path(path)):
                if each != folder.parent and not _is_link(each):
                    each.chmod(0o700)
            if function in (os.unlink, os.rmdir):
                function(path)

    shutil.rmtree(folder, onexc=make_writable)


def sizes(refs: Iterable[str], seconds: float = 1) -> dict[str, int]:
    """The bytes in each session's folder. After ``seconds`` the rest is not counted any more."""
    deadline = time.monotonic() + seconds
    found = {}
    for ref in refs:
        if time.monotonic() > deadline:
            break
        if folder_of(ref).is_dir() and not _is_link(folder_of(ref)):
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
