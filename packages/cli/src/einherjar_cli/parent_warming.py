"""Schedule best-effort parent warming for the lifetime of a worker wait."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from math import isfinite
from pathlib import Path
from typing import BinaryIO

from einherjar_cli.state.paths import config_dir
from einherjar_cli.transport.parent_cache import OpenCodeParent, ParentUnavailable, discover_parent

_OWNER_RETRY = 2.0
_ACTIVITY_RECHECK = 30.0


@dataclass(frozen=True)
class Attempt:
    request_id: str
    requested_at: float
    attempted_at: float
    outcome: str


@dataclass(frozen=True)
class WarmingStatus:
    check_at: float | None = None
    sending: bool = False


def _report(observer: Callable[[WarmingStatus], None] | None, status: WarmingStatus) -> None:
    if observer is not None:
        try:
            observer(status)
        except Exception:
            # The tray is observational. An unavailable observer cannot stop warming.
            pass


def _take_lock(handle: BinaryIO) -> bool:
    """Lock a stable file; the OS releases ownership even if this process dies."""
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _read_attempt(path: Path) -> Attempt | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(raw, dict):
        raise ValueError("invalid warming checkpoint")
    attempt = Attempt(**raw)
    if (
        not isinstance(attempt.request_id, str)
        or not attempt.request_id
        or type(attempt.requested_at) not in (int, float)
        or type(attempt.attempted_at) not in (int, float)
        or not isfinite(attempt.requested_at)
        or not isfinite(attempt.attempted_at)
        or not 0 < attempt.requested_at <= attempt.attempted_at
        or attempt.outcome not in ("pending", "hit", "failed")
    ):
        raise ValueError("invalid warming checkpoint")
    return attempt


def _save_attempt(path: Path, attempt: Attempt) -> None:
    # Only the lock owner writes, and its temporary file never serves as a checkpoint.
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(asdict(attempt)), encoding="utf-8")
    pending.replace(path)


def _check_deadline(
    parent: OpenCodeParent,
    path: Path,
    stop: threading.Event,
    clock: Callable[[], float],
    observer: Callable[[WarmingStatus], None] | None = None,
) -> float:
    def waiting(delay: float = _ACTIVITY_RECHECK, check_at: float | None = None) -> float:
        _report(observer, WarmingStatus(check_at=check_at))
        return delay

    activity = parent.observe()
    if activity is None or stop.is_set():
        return waiting()
    requested_at = activity.requested_at
    try:
        attempt = _read_attempt(path)
    except (OSError, TypeError, ValueError):
        # A corrupt checkpoint may hide a send. Only a newer ordinary request can supersede it.
        if requested_at <= path.stat().st_mtime:
            return waiting()
        attempt = None

    latest = requested_at
    if attempt is not None:
        if attempt.request_id == activity.request_id:
            if attempt.outcome != "hit":
                return waiting()
            latest = attempt.attempted_at
        elif requested_at <= attempt.requested_at:
            return waiting()

    now = clock()
    age = now - latest
    if not 0 <= age < activity.lifetime:
        return waiting()
    if age < activity.interval:
        return waiting(activity.interval - age, latest + activity.interval)
    if not activity.safe:
        return waiting()

    due = latest + activity.interval
    expires = latest + activity.lifetime
    pending = None

    def reserve_send() -> bool:
        nonlocal pending
        send_time = clock()
        if stop.is_set() or not due <= send_time < expires:
            return False
        # Write ahead of the subprocess so a successor cannot repeat an uncertain send.
        attempt = Attempt(activity.request_id, requested_at, send_time, "pending")
        _save_attempt(path, attempt)
        pending = attempt
        if observer is not None and not stop.is_set() and due <= clock() < expires:
            _report(observer, WarmingStatus(sending=True))
        return not stop.is_set() and due <= clock() < expires

    try:
        hit = parent.warm(reserve_send)
    except Exception:
        hit = False
    if pending is None:
        return waiting()
    _save_attempt(path, replace(pending, outcome="hit" if hit else "failed"))
    if not hit:
        return waiting()
    check_at = pending.attempted_at + activity.interval
    return waiting(max(0.0, check_at - clock()), check_at)


def _wait_for_parent(stop: threading.Event) -> OpenCodeParent | None:
    while not stop.is_set():
        try:
            return discover_parent(stop)
        except ParentUnavailable:
            stop.wait(_ACTIVITY_RECHECK)
    return None


def _run(stop: threading.Event, observer: Callable[[WarmingStatus], None] | None) -> None:
    try:
        parent = _wait_for_parent(stop)
        if parent is None or stop.is_set():
            return
        root = config_dir() / "parent-warming"
        root.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(parent.key.encode()).hexdigest()
        checkpoint = root / f"{key}.json"
        with (root / f"{key}.lock").open("a+b") as lock:
            while not stop.is_set() and not _take_lock(lock):
                stop.wait(_OWNER_RETRY)
            while not stop.is_set():
                stop.wait(_check_deadline(parent, checkpoint, stop, time.time, observer))
    except Exception:
        # Optional warming and its local bookkeeping cannot fail the worker turn.
        return
    finally:
        _report(observer, WarmingStatus())


@contextmanager
def warm_parent_during_wait(
    enabled: bool, observer: Callable[[WarmingStatus], None] | None = None
) -> Iterator[None]:
    if not enabled:
        yield
        return
    stop = threading.Event()
    try:
        threading.Thread(
            target=_run, args=(stop, observer), daemon=True, name="parent-warming"
        ).start()
    except RuntimeError:
        pass
    try:
        yield
    finally:
        # The adapter checks cancellation before starting a subprocess. Any already
        # accepted request is bounded separately and must not delay worker delivery.
        stop.set()
