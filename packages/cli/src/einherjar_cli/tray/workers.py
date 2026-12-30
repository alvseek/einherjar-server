"""What the tray shows about open Claude Code workers, and what its menu can do."""

from __future__ import annotations

import os
import signal
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from einherjar_cli.keeper import link, records
from einherjar_cli.keeper.records import OpenWorker
from einherjar_cli.tray.activity import TrayStatus

#: The longest text Windows shows for an icon.
_TIP = 127
WORDS = {
    "asking": "needs an answer",
    "working": "working",
    "waiting": "waiting",
    "closing": "closing",
}


@dataclass(frozen=True)
class View:
    """One icon: its picture, its text and the workers in its menu."""

    image: str
    title: str
    workers: tuple[OpenWorker, ...]


def label(worker: OpenWorker) -> str:
    name = worker.task or os.path.basename(worker.folder) or worker.session_ref[:8]
    return f"{_short(name, 40)}: {WORDS.get(worker.state, worker.state)}"


def menu_line(worker: OpenWorker, now: float) -> str:
    silence = worker.silence(now)
    return f"{label(worker)}, {silence}" if silence else label(worker)


def _short(text: str, length: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= length else text[: length - 1] + "…"


def asked(worker: OpenWorker) -> str:
    """What it asks, and how many questions are open when there are several."""
    question = worker.question or {}
    count = f"(1 of {question['more'] + 1}) " if question.get("more") else ""
    return count + question.get("text", "")


def _question(workers: list[OpenWorker]) -> str | None:
    asking = next((worker for worker in workers if worker.state == "asking"), None)
    if asking is None:
        return None
    return _short(f"{asking.task or 'A worker'} asks: {asked(asking)}", _TIP - 12)


def view_workers(workers: list[OpenWorker], activity: TrayStatus, now: float) -> View | None:
    """The icon for all workers but the shared one. ``activity`` is what runs without a keeper."""
    mine = [worker for worker in workers if worker.kind != "shared"]
    if not mine and not activity.workers and not activity.warming:
        return None
    working = activity.workers + sum(worker.state != "waiting" for worker in mine)
    waiting = sum(worker.state == "waiting" for worker in mine)
    question = _question(mine)
    if question:
        return View("asking", f"Einherjar: {question}", tuple(mine))
    title = f"Einherjar: {working} working, {waiting} waiting"
    if activity.warming:
        return View("warming", f"{title} · {activity.warming_text(now)}", tuple(mine))
    return View("running" if working else "waiting", title, tuple(mine))


def view_shared(workers: list[OpenWorker]) -> View | None:
    shared = [worker for worker in workers if worker.kind == "shared"]
    if not shared:
        return None
    question = _question(shared)
    if question:
        return View("asking", f"Shared: {question}", tuple(shared))
    image = "shared-waiting" if shared[0].state == "waiting" else "shared-working"
    return View(image, _short(f"Shared worker: {label(shared[0])}", _TIP), tuple(shared))


def close(worker: OpenWorker, say: Callable[[str], None]) -> None:
    """Wrap up and close, and say what did not work or was left. This can take minutes."""
    try:
        answer = link.call(worker.keeper, worker.key, {"do": "close"})
    except link.NotReachable as exc:
        say(f"{label(worker)}. It was not closed: {exc}")
        return
    if answer["event"] not in ("closed", "ended"):
        say(f"{label(worker)}. It stays open: {_short(answer.get('text', ''), 150)}")
    elif answer.get("left"):
        name = _short(worker.task or "A worker", 40)
        say(f"{name} was closed. Left in its folder: {_short(answer['left'], 150)}")


def force_quit(worker: OpenWorker) -> None:
    """End a worker at once. Its conversation stays on disk up to here."""
    try:
        link.call(worker.keeper, worker.key, {"do": "kill"})
    except link.NotReachable:
        # Its Claude ends with it. The start time makes sure that it is still the same process.
        if records.process_birth(worker.pid) == worker.birth:
            with suppress(OSError):
                os.kill(worker.pid, signal.SIGTERM)
