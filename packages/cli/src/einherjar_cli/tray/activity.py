"""Publish local worker wait activity without making worker delivery wait for the tray."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from math import ceil
from pathlib import Path

from einherjar_cli.parent_warming import WarmingStatus
from einherjar_cli.state.paths import config_dir, default_config_dir
from einherjar_cli.tray.windows import desktop_session, ensure_helper, process_birth

_POLL_SECONDS = 0.5
_RECORD = re.compile(r"(\d{1,10})-(\d{1,20})-[a-f0-9]{32}\.json")


@dataclass(frozen=True)
class TrayStatus:
    workers: int
    check_at: float | None = None
    sending: bool = False

    def warming_text(self, now: float) -> str:
        if self.sending or self.check_at is None:
            return "Sending warming request"
        minutes = ceil((self.check_at - now) / 60)
        if minutes <= 0:
            return "Next warming check due now"
        return f"Next warming check in {minutes} min"

    @property
    def warming(self) -> bool:
        return self.sending or self.check_at is not None


def read_activity(root: Path, birth: Callable[[int], int | None] = process_birth) -> TrayStatus:
    workers = 0
    deadlines = []
    sending = False
    for record in root.glob("*.json"):
        match = _RECORD.fullmatch(record.name)
        if match is None:
            continue
        pid, expected_birth = map(int, match.groups())
        if not 0 < pid <= 0xFFFFFFFF or birth(pid) != expected_birth:
            with suppress(OSError):
                record.unlink(missing_ok=True)
                record.with_suffix(".tmp").unlink(missing_ok=True)
            continue
        try:
            text = record.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue  # The wait ended while we were reading the directory.
        except (OSError, UnicodeError):
            text = ""
        try:
            status = json.loads(text)
        except ValueError:
            status = None
        # A wait for a worker with a keeper is not counted: the keeper's own file is.
        workers += not (isinstance(status, dict) and status.get("has_keeper") is True)
        if isinstance(status, dict):
            sending |= status.get("sending") is True
            check_at = status.get("check_at")
            if type(check_at) in (int, float) and 0 < check_at < float("inf"):
                deadlines.append(check_at)
    return TrayStatus(workers, min(deadlines, default=None), sending)


def _status_root(session: int, icon: str = "workers") -> Path:
    # A keeper and an icon get the folder by name, also when it is the usual one.
    if config_dir() != default_config_dir():
        base = config_dir()
    else:
        local_app_data = os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
        base = Path(local_app_data) / "einherjar"
    root = base / "tray" / str(session)
    return (root if icon == "workers" else root / icon).resolve()


def show_icon(icon: str) -> None:
    """Start the program that shows an icon, ``workers`` or ``shared``, unless it runs."""
    if sys.platform != "win32" or (config_dir() / "no-tray").exists():
        return
    with suppress(OSError, RuntimeError):
        session = desktop_session()
        if session is not None:
            root = _status_root(session, icon)
            root.mkdir(parents=True, exist_ok=True)
            ensure_helper(root, icon)


def _discard(record: Path) -> None:
    # Retry in the publisher thread if a reader still has the status file open.
    for _ in range(4):
        try:
            record.unlink(missing_ok=True)
            record.with_suffix(".tmp").unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.05)
        except OSError:
            return


class _Publisher:
    def __init__(self, has_keeper: bool = False) -> None:
        self.has_keeper = has_keeper
        self.stopped = threading.Event()
        self.changed = threading.Event()
        self.status = WarmingStatus()

    def report(self, status: WarmingStatus) -> None:
        if not self.stopped.is_set() and status != self.status:
            self.status = status
            self.changed.set()

    def close(self) -> None:
        self.stopped.set()
        self.changed.set()

    def run(self) -> None:
        record = None
        try:
            session = desktop_session()
            pid = os.getpid()
            birth = process_birth(pid)
            is_unwanted = (config_dir() / "no-tray").exists()
            if session is None or birth is None or is_unwanted or self.stopped.is_set():
                return
            root = _status_root(session)
            root.mkdir(parents=True, exist_ok=True)
            record = root / f"{pid}-{birth}-{uuid.uuid4().hex}.json"
            self._publish(record)
        except Exception:
            # The publisher is best-effort and never owns the worker lifecycle.
            return
        finally:
            if record is not None:
                _discard(record)

    def _publish(self, record: Path) -> None:
        last = None
        pending = record.with_suffix(".tmp")
        while not self.stopped.is_set():
            self.changed.clear()
            status = self.status
            if status != last:
                try:
                    body = {**asdict(status), "has_keeper": self.has_keeper}
                    pending.write_text(json.dumps(body), encoding="utf-8")
                    pending.replace(record)
                except OSError:
                    # Readers or antivirus can briefly hold the old name on Windows.
                    pass
                else:
                    last = status
            if last is not None and not self.stopped.is_set():
                with suppress(OSError, RuntimeError):
                    ensure_helper(record.parent)
            self.changed.wait(_POLL_SECONDS)


@contextmanager
def worker_tray_wait(
    has_keeper: bool = False,
) -> Iterator[Callable[[WarmingStatus], None] | None]:
    if sys.platform != "win32":
        yield None
        return
    publisher = _Publisher(has_keeper)
    try:
        threading.Thread(target=publisher.run, name="tray-activity", daemon=True).start()
    except RuntimeError:
        yield None
        return
    try:
        yield publisher.report
    finally:
        publisher.close()
