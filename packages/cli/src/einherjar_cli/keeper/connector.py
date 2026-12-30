"""``einherjar connector``: this machine's open workers in Joro's voice, to see and to talk to.

Voice starts it as its child and talks to it over input and output, one JSON object a line. The
agreement is ``tests/agent-connector.yaml``. It needs neither a sign-in nor the registry.

What happens in a talk is up to the worker's keeper, see ``talk.py``. This program passes it on, and
answers for a keeper that does not: every message that wants an answer gets one, in time.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import traceback
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from einherjar_cli.keeper import link, records
from einherjar_cli.keeper.reading import NoTranscript, write_page
from einherjar_cli.keeper.records import OpenWorker
from einherjar_cli.keeper.turns import ask_keeper

_PROTOCOL = 1
_LOOK_SECONDS = 0.4
#: Voice waits 5 seconds for ``stopped``, and 3 for the end once it has closed the input.
_STOP_SECONDS = 4
_END_SECONDS = 2
#: ``joined`` and ``refused`` within 5 seconds, and the same for the end of one reply.
_JOIN_SECONDS = 4
_REPLY_STOP_SECONDS = 4.5
#: For the whole text of a question that is only shown.
_QUESTION_SECONDS = 2
_SHORT = 200
#: A line may have 1,000,000 bytes, and one sign can take six of them.
_MOST = 150_000


def _one_line(text: str, length: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= length else text[: length - 1] + "…"


def _agent(worker: OpenWorker, ref: str) -> dict:
    task = _one_line(worker.task, _SHORT) or Path(worker.folder).name
    agent = {"id": ref, "platform": worker.platform, "task": task}
    if worker.agent:
        agent["name"] = _one_line(worker.agent, _SHORT)
    return {**agent, "state": worker.state}


def _within(
    seconds: float, act: Callable[[], object], too_late: Callable[[object], None] | None = None
) -> object | None:
    """What it returns, or ``None`` when it takes longer. ``too_late`` gets the result then."""
    found: queue.Queue = queue.Queue(1)
    deciding, is_over = threading.Lock(), threading.Event()

    def run() -> None:
        result = act()
        with deciding:
            if not is_over.is_set():
                found.put(result)
                return
        if too_late is not None:
            too_late(result)

    threading.Thread(target=run, daemon=True).start()
    try:
        return found.get(timeout=seconds)
    except queue.Empty:
        with deciding:
            is_over.set()
            return None if found.empty() else found.get()


@dataclass(eq=False)
class _Joined:
    """The worker they are with, or were with while its last answers are on the way."""

    keeper: str
    #: Stays the same for voice, also when the worker gets a new session.
    id: str
    title: str
    line: link.Line
    #: What the keeper still has to answer.
    words: set[str] = field(default_factory=set)
    stops: set[str] = field(default_factory=set)
    notes: set[str] = field(default_factory=set)
    #: The question it asks now, whole, and what voice got of it.
    asked: dict | None = None
    is_whole: bool = True
    reader: threading.Thread | None = None


class Connector:
    def __init__(self, lines: BinaryIO, out: BinaryIO) -> None:
        self._lines, self._out = lines, out
        self._writing = threading.Lock()
        self._has_begun = False
        self._stops: list[threading.Thread] = []
        #: What one talk or the list says stays together, and is kept with what is remembered of it.
        self._changing = threading.RLock()
        #: What voice knows: the agents, their keepers, and the question of each keeper.
        self._here: dict | None = None
        self._keepers: set[str] = set()
        self._questions: dict[str, dict] = {}
        #: By its id: the text of a question, and whether that is all of it.
        self._texts: dict[str, tuple[str, bool]] = {}
        self._todo: queue.Queue[dict] = queue.Queue()
        self._with: _Joined | None = None
        self._talks: list[_Joined] = []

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
                can = {
                    "can": ["stop", "questions", "talk", "note", "page"],
                    "replaces": ["workers"],
                }
                self._say({"kind": "ready", "protocol": _PROTOCOL, **can})
                self._start(self._watch)
                self._start(self._serve)
            elif message.get("kind") == "stop" and message.get("scope") == "everything":
                # Beside everything else: it is the emergency brake.
                stop = threading.Thread(target=self._stop, args=(message.get("id"),), daemon=True)
                stop.start()
                self._stops.append(stop)
            elif message.get("kind") in _HANDLED:
                self._todo.put(message)
        deadline = time.monotonic() + _END_SECONDS
        for stop in self._stops:
            stop.join(max(deadline - time.monotonic(), 0))

    @staticmethod
    def _start(act: Callable[..., None], *given) -> threading.Thread:
        """A part that fails ends all: voice cannot see that nothing comes any more, but an end."""

        def run() -> None:
            try:
                act(*given)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                os._exit(1)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def _say(self, message: dict) -> None:
        with self._writing:
            self._out.write(json.dumps(message).encode("ascii") + b"\n")
            self._out.flush()

    # --- which agents are there -----------------------------------------------------------

    def _watch(self) -> None:
        while True:
            self._tell(self._look())
            time.sleep(_LOOK_SECONDS)

    def _look(self) -> list[OpenWorker]:
        workers = records.open_workers()
        gone = self._keepers - {worker.keeper for worker in workers}
        if gone:
            # What a talk still says comes before its agent is gone.
            for talk in [talk for talk in self._talks if talk.keeper in gone and talk.reader]:
                talk.reader.join(1)
            # Closed, or its file was just being replaced. Voice would drop its question.
            time.sleep(0.05)
            workers = records.open_workers()
        return workers

    def _ref(self, worker: OpenWorker) -> str:
        """The id voice knows it by."""
        known = (talk.id for talk in reversed(self._talks) if talk.keeper == worker.keeper)
        return next(known, worker.session_ref)

    def _tell(self, workers: list[OpenWorker]) -> None:
        # In an order that does not change with every reply.
        workers = sorted(workers, key=lambda worker: (worker.opened, worker.session_ref))
        shown = {worker.keeper: self._question(worker) for worker in workers}
        with self._changing:
            agents = [_agent(worker, self._ref(worker)) for worker in workers]
            here = {"kind": "here", "agents": agents}
            self._keepers = set(shown)
            if here != self._here:
                self._here = here
                self._say(here)
            for keeper in [keeper for keeper in self._questions if keeper not in shown]:
                del self._questions[keeper]
            for worker in workers:
                if self._with is None or self._with.keeper != worker.keeper:
                    self._ask(worker.keeper, self._ref(worker), shown[worker.keeper])

    def _ask(self, keeper: str, ref: str, question: dict | None) -> None:
        if question != self._questions.get(keeper):
            self._say({"kind": "question", "agent": ref, "question": question})
            if question is None:
                del self._questions[keeper]
            else:
                self._questions[keeper] = question

    def _question(self, worker: OpenWorker) -> dict | None:
        """What they have to see of an agent they are not with: a question brought to them."""
        asked = worker.question
        if worker.state != "asking" or not worker.with_user or not asked:
            return None
        text, is_whole = self._text_of(worker, asked)
        reason = _one_line(asked.get("reason") or "", _SHORT)
        named = {"id": asked["id"], "text": text, "whole": is_whole, "reason": reason}
        return {**named, "for": "show"}

    def _text_of(self, worker: OpenWorker, asked: dict) -> tuple[str, bool]:
        """The file has a short text only. The keeper has all of it, unless it is an older one."""
        if asked["id"] not in self._texts:

            def ask() -> dict:
                try:
                    return ask_keeper(worker, do="question").answer
                except link.NotReachable:
                    return {}

            answer = _within(_QUESTION_SECONDS, ask) or {}
            is_it = answer.get("event") == "question" and answer.get("id") == asked["id"]
            text = answer["text"] if is_it else asked["text"]
            self._texts[asked["id"]] = text[:_MOST], is_it and len(text) <= _MOST
        return self._texts[asked["id"]]

    # --- a talk ---------------------------------------------------------------------------

    def _serve(self) -> None:
        while True:
            message = self._todo.get()
            # One that lacks what it needs is not of the agreement, and is ignored.
            with suppress(KeyError):
                getattr(self, _HANDLED[message["kind"]])(message)

    def _joined_as(self, message: dict) -> _Joined | None:
        joined = self._with
        return joined if joined is not None and joined.id == message["agent"] else None

    def _on_join(self, message: dict) -> None:
        ref = message["agent"]
        workers = records.open_workers()
        worker = next((each for each in workers if self._ref(each) == ref), None)
        if worker is None:
            refusal = {"code": "closed", "why": "This agent is not open any more."}
        elif self._with is not None:
            refusal = {"code": "failed", "why": f"You are with {self._with.title} still."}
        else:
            refusal = self._join(worker, ref)
        if refusal is not None:
            self._say({"kind": "refused", "to": "join", "agent": ref, **refusal})

    def _join(self, worker: OpenWorker, ref: str) -> dict | None:
        """Why it did not work, or nothing."""
        title = _one_line(records.title(worker), _SHORT)

        def open_line() -> tuple[link.Line, dict] | dict:
            try:
                line = link.Line(link.connect(worker.keeper, worker.key))
            except link.NotReachable:
                return {}
            line.send({"do": "join"})
            first = line.receive(_JOIN_SECONDS) or {}
            if first.get("kind") != "joined":
                line.close()
                return first
            return line, first

        def close(result: object) -> None:
            if isinstance(result, tuple):
                result[0].close()

        found = _within(_JOIN_SECONDS, open_line, too_late=close)
        if isinstance(found, tuple):
            joined = _Joined(worker.keeper, ref, title, found[0])
            with self._changing:
                self._with = joined
                self._talks.append(joined)
                self._say({"kind": "joined", "agent": ref})
                joined.reader = self._start(self._read, joined)
            return None
        if found and found.get("kind") == "refused":
            return {"code": found["code"], "why": found["why"]}
        if found and "event" in found:
            why = f"{title} cannot be joined, because an older version started it. Close it first."
            return {"code": "older", "why": why}
        return {"code": "failed", "why": f"{title} does not react. Look at Einherjar's tray icon."}

    def _on_say(self, message: dict) -> None:
        joined, number, text = self._joined_as(message), message["id"], message["text"]
        if joined is None:
            why = "You are not with this agent any more."
            self._say({"kind": "returned", "agent": message["agent"], "id": number, "why": why})
            return
        with self._changing:
            joined.words.add(number)
        more = {"spoken": message.get("spoken") is True, "when": message.get("when", "ask")}
        joined.line.send({"kind": "say", "id": number, "text": text, **more})

    def _on_answer(self, message: dict) -> None:
        joined, question = self._joined_as(message), message["question"]
        why = ""
        if joined is None:
            code, why = "over", "You are not with this agent any more."
        elif message["allow"] is True and joined.asked and not joined.is_whole:
            # Voice does not send it. Nobody allows what they have not seen.
            code, why = "failed", "This question was too long to be shown whole. Only no counts."
        if why:
            named = {"agent": message["agent"], "question": question}
            self._say({"kind": "refused", "to": "answer", **named, "code": code, "why": why})
            return
        more = {"allow": message["allow"] is True, "reason": message.get("reason") or ""}
        joined.line.send({"kind": "answer", "question": question, **more})

    def _on_stop(self, message: dict) -> None:
        joined, number = self._joined_as(message), message["id"]
        if joined is None:
            why = "You are not with this agent any more."
            self._say({"kind": "stopped", "id": number, "ok": False, "why": why})
            return
        with self._changing:
            joined.stops.add(number)
        joined.line.send({"kind": "stop", "id": number})
        late = threading.Timer(_REPLY_STOP_SECONDS, self._not_stopped, (joined, number))
        late.daemon = True
        late.start()

    def _not_stopped(self, joined: _Joined, number: str) -> None:
        with self._changing:
            if number in joined.stops:
                joined.stops.remove(number)
                why = f"{joined.title} did not react. Look at Einherjar's tray icon."
                self._say({"kind": "stopped", "id": number, "ok": False, "why": why})

    def _on_leave(self, message: dict) -> None:
        joined, number = self._joined_as(message), message["note"] is True and message["id"]
        if joined is None:
            if number:
                self._no_note(message["agent"], number)
            return
        with self._changing:
            self._with = None
            if number:
                joined.notes.add(number)
        joined.line.send({"kind": "leave", "note": bool(number), "id": number or ""})

    def _no_note(self, ref: str, number: str) -> None:
        self._say({"kind": "note", "agent": ref, "id": number, "text": None, "changed": None})

    def _on_page(self, message: dict) -> None:
        # Beside the talk: a long session takes a moment.
        self._start(self._write_page, message["agent"], self._joined_as(message))

    def _write_page(self, ref: str, joined: _Joined | None) -> None:
        workers = records.open_workers()
        worker = next((each for each in workers if joined and each.keeper == joined.keeper), None)
        code, why = "closed", "This agent is not open any more."
        if worker is not None:
            try:
                asked = joined.asked["text"] if joined.asked else ""
                page = write_page(worker.session_ref, joined.title, asked)
                self._say({"kind": "page_ready", "agent": ref, "path": str(page)})
                return
            except NoTranscript:
                code, why = "failed", "There is nothing to read of this agent yet."
            except OSError as exc:
                code, why = "failed", _one_line(f"The page was not written: {exc}", _SHORT)
        self._say({"kind": "refused", "to": "page", "agent": ref, "code": code, "why": why})

    # --- what its keeper says -------------------------------------------------------------

    def _read(self, joined: _Joined) -> None:
        for message in joined.line:
            with self._changing:
                self._pass_on(joined, message)
        joined.line.close()
        with self._changing:
            self._end(joined, f"{joined.title} cannot be reached any more.")
            self._talks.remove(joined)

    def _pass_on(self, joined: _Joined, message: dict) -> None:
        kind = message.get("kind")
        if kind == "left":
            self._end(joined, message["why"])
        elif kind == "question":
            self._pass_question(joined, message["question"])
        elif kind == "stopped":
            if message["id"] in joined.stops:  # Otherwise it was too late.
                joined.stops.remove(message["id"])
                self._say(message)
        else:
            if kind in ("arrived", "returned", "busy"):
                joined.words.discard(message["id"])
            elif kind == "note":
                joined.notes.discard(message["id"])
            if len(message.get("text") or "") > _MOST:
                cut = "\n\n… It is longer. Read the page of this conversation."
                message = {**message, "text": message["text"][:_MOST] + cut}
            self._say({**message, "agent": joined.id})

    def _pass_question(self, joined: _Joined, asked: dict | None) -> None:
        joined.asked = asked
        if asked is not None:
            joined.is_whole = len(asked["text"]) <= _MOST
            asked = {**asked, "text": asked["text"][:_MOST], "whole": joined.is_whole}
        self._ask(joined.keeper, joined.id, asked)

    def _end(self, joined: _Joined, why: str) -> None:
        """What the keeper has not answered, it never will."""
        for number in sorted(joined.words):
            text = "The agent ended, and nobody knows whether it got these words."
            self._say({"kind": "returned", "agent": joined.id, "id": number, "why": text})
        for number in sorted(joined.stops):
            self._say({"kind": "stopped", "id": number, "ok": True})
        for number in sorted(joined.notes):
            self._no_note(joined.id, number)
        joined.words.clear()
        joined.stops.clear()
        joined.notes.clear()
        if self._with is joined:
            self._with = None
            self._say({"kind": "left", "agent": joined.id, "why": _one_line(why, _SHORT)})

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


#: What belongs to a talk, one after the other.
_HANDLED = {
    "join": "_on_join",
    "leave": "_on_leave",
    "say": "_on_say",
    "answer": "_on_answer",
    "stop": "_on_stop",
    "page": "_on_page",
}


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
