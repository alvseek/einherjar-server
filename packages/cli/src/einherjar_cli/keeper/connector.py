"""``einherjar connector``: shows this machine's open workers to Joro's voice.

Voice starts it as its child and talks to it over input and output, one JSON object a line. The
agreement is ``tests/agent-connector.yaml``. It needs neither a sign-in nor the registry, and it
changes nothing except for ``stop``.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import BinaryIO

from einherjar_cli.keeper import link, records
from einherjar_cli.keeper.records import OpenWorker
from einherjar_cli.keeper.turns import ask_keeper

_PROTOCOL = 1
_LOOK_SECONDS = 0.4
#: Voice waits 5 seconds for ``stopped``, and 3 for the end once it has closed the input.
_STOP_SECONDS = 4
_END_SECONDS = 2
_SHORT, _LONG = 200, 2000


def _one_line(text: str, length: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= length else text[: length - 1] + "…"


def _agent(worker: OpenWorker) -> dict:
    task = _one_line(worker.task, _SHORT) or Path(worker.folder).name
    agent = {"id": worker.session_ref, "platform": worker.platform, "task": task}
    if worker.agent:
        agent["name"] = _one_line(worker.agent, _SHORT)
    return {**agent, "state": worker.state}


def _question(worker: OpenWorker) -> dict | None:
    """What the user has to see: only a question that was brought to them."""
    asked = worker.question
    if worker.state != "asking" or not worker.with_user or not asked:
        return None
    return {
        "id": asked["id"],
        "text": _one_line(asked["text"], _LONG),
        "reason": _one_line(asked.get("reason") or "", _LONG),
        "for": "show",
    }


class Connector:
    def __init__(self, lines: BinaryIO, out: BinaryIO) -> None:
        self._lines, self._out = lines, out
        self._writing = threading.Lock()
        self._has_begun = False
        self._stops: list[threading.Thread] = []
        #: What voice knows.
        self._here: dict | None = None
        self._questions: dict[str, dict] = {}

    def run(self) -> None:
        """Until the input is closed."""
        for line in self._lines:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("kind") == "hello" and not self._has_begun:
                self._has_begun = True
                can = {"can": ["stop", "questions"], "replaces": ["workers"]}
                self._say({"kind": "ready", "protocol": _PROTOCOL, **can})
                threading.Thread(target=self._watch, daemon=True).start()
            elif message.get("kind") == "stop" and message.get("scope") == "everything":
                # Beside everything else: it is the emergency brake.
                stop = threading.Thread(target=self._stop, args=(message.get("id"),), daemon=True)
                stop.start()
                self._stops.append(stop)
        deadline = time.monotonic() + _END_SECONDS
        for stop in self._stops:
            stop.join(max(deadline - time.monotonic(), 0))

    def _say(self, message: dict) -> None:
        with self._writing:
            self._out.write(json.dumps(message).encode("ascii") + b"\n")
            self._out.flush()

    # --- which agents are there -----------------------------------------------------------

    def _watch(self) -> None:
        try:
            while True:
                self._tell(self._look())
                time.sleep(_LOOK_SECONDS)
        except Exception:  # noqa: BLE001 - voice cannot see that nothing comes any more, but an end
            traceback.print_exc()
            os._exit(1)

    def _look(self) -> list[OpenWorker]:
        workers = records.open_workers()
        known = {agent["id"] for agent in (self._here or {}).get("agents", ())}
        if known - {worker.session_ref for worker in workers}:
            # Closed, or its file was just being replaced. Voice would drop its question.
            time.sleep(0.05)
            workers = records.open_workers()
        return workers

    def _tell(self, workers: list[OpenWorker]) -> None:
        # In an order that does not change with every reply.
        workers = sorted(workers, key=lambda worker: (worker.opened, worker.session_ref))
        here = {"kind": "here", "agents": [_agent(worker) for worker in workers]}
        if here != self._here:
            self._here = here
            self._say(here)
        before = self._questions
        self._questions = {
            worker.session_ref: question for worker in workers if (question := _question(worker))
        }
        for worker in workers:
            question = self._questions.get(worker.session_ref)
            if question != before.get(worker.session_ref):
                self._say({"kind": "question", "agent": worker.session_ref, "question": question})

    # --- the emergency brake --------------------------------------------------------------

    def _stop(self, number: str) -> None:
        """Interrupt every worker, and answer in time also when one of them does not react."""
        stopped: set[str] = set()

        def stop(worker: OpenWorker) -> None:
            try:
                if ask_keeper(worker, do="stop").event in ("interrupted", "idle", "ended"):
                    stopped.add(worker.keeper)
            except link.NotReachable:
                if records.process_birth(worker.pid) != worker.birth:
                    stopped.add(worker.keeper)  # It has ended, and its Claude with it.

        workers = records.open_workers()
        threads = [threading.Thread(target=stop, args=(each,), daemon=True) for each in workers]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + _STOP_SECONDS
        for thread in threads:
            thread.join(max(deadline - time.monotonic(), 0))
        left = [records.title(worker) for worker in workers if worker.keeper not in stopped]
        answer: dict = {"kind": "stopped", "id": number, "ok": not left}
        if left:
            names = _one_line("; ".join(left), _SHORT)
            answer["why"] = f"Did not react: {names}. Look at Einherjar's tray icon."
        self._say(answer)


def run() -> None:
    """The command. Nothing but the agreed lines may go to the output."""
    out, sys.stdout = sys.stdout.buffer, sys.stderr
    code = 0
    try:
        Connector(sys.stdin.buffer, out).run()
    except Exception:  # noqa: BLE001 - its end tells voice, and the reason goes to the errors
        traceback.print_exc()
        code = 1
    # At once: a worker that does not react must not hold the process.
    os._exit(code)
