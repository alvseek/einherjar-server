"""Start a keeper that outlives the command that needs it."""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict

from einherjar_cli.keeper import link, records
from einherjar_cli.keeper.service import Start
from einherjar_cli.parent_warming import _take_lock
from einherjar_cli.state.paths import config_dir

_START_SECONDS = 30
#: What belongs to the session that calls, not to the worker it starts.
_CALLER_ONLY = {
    "AI_AGENT",
    "CLAUDECODE",
    "CLAUDE_AGENT_SDK_VERSION",
    "CLAUDE_CODE_CHILD_NOTES_DIR",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_EFFORT",
    "CLAUDE_PID",
}
KIND_VARIABLE = "EINHERJAR_WORKER"


OPEN_ALREADY = "another command has just opened this worker; send the message again"
SHARED_TAKEN = "the shared worker is open already"
_shared_lock = None


def claim_shared() -> bool:
    """Become the one shared worker of this machine, for as long as this process lives."""
    global _shared_lock
    path = records.open_dir() / "shared.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    if not _take_lock(handle):
        handle.close()
        return False
    _shared_lock = handle
    return True


@contextmanager
def opening() -> Iterator[None]:
    """One keeper at a time looks whether its session is open and puts its own file there."""
    path = records.open_dir() / "opening.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + _START_SECONDS
    with path.open("a+b") as handle:
        while not _take_lock(handle):
            if time.monotonic() > deadline:
                raise KeeperError("another worker has been opening for too long")
            time.sleep(0.02)
        yield


class KeeperError(RuntimeError):
    """The keeper did not start."""


def worker_env(kind: str) -> dict[str, str]:
    """The caller's environment for a worker, which is told what kind it is."""
    env = {name: value for name, value in os.environ.items() if name not in _CALLER_ONLY}
    return {**env, KIND_VARIABLE: kind}


def _launch(keeper: str) -> None:
    root = config_dir()
    root.mkdir(parents=True, exist_ok=True)
    arguments = [keeper, str(root)]
    if sys.platform == "win32":
        from einherjar_cli.tray.windows import launch_hidden

        if not launch_hidden("einherjar_cli.keeper", arguments, root):
            raise KeeperError(
                "pythonw.exe is missing next to this Python, so nothing can stay open"
            )
        return
    subprocess.Popen(
        [sys.executable, "-I", "-m", "einherjar_cli.keeper", *arguments],
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def key_file(keeper: str):
    return records.open_dir() / f"{keeper}.key"


def open_worker(start: Start) -> tuple[str, str]:
    """Open a worker and return its keeper's id and key. It has no task yet."""
    keeper, key = uuid.uuid4().hex, secrets.token_hex(32)
    path = key_file(keeper)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The environment can hold credentials, so it goes over the connection and never to disk.
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as file:
        file.write(key)
    try:
        _launch(keeper)
        deadline = time.monotonic() + _START_SECONDS
        while True:
            try:
                answer = link.call(keeper, key, {"do": "open", "start": asdict(start)})
                break
            except link.NotReachable as exc:
                if time.monotonic() > deadline:
                    raise KeeperError(f"the worker's keeper did not start: {exc}") from exc
                time.sleep(0.05)
    finally:
        records.remove(path)
    if answer.get("event") != "opened":
        raise KeeperError(answer.get("text") or "the worker could not be opened")
    return keeper, key
