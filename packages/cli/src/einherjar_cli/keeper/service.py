"""A keeper: the states of one open worker, and what may be asked of it in each.

Requests come on threads of their own and Claude's words on another, so every change happens under
one lock. What a turn leads to is an *outcome*: a reply, a question, or an end. Outcomes are
numbered, and whoever waits gets the first one after the moment they began to wait.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace

from einherjar_cli.keeper import records
from einherjar_cli.keeper.claude import ClaudeClosed, OpenClaude, Question, Reply
from einherjar_cli.keeper.records import KnownWorker, OpenWorker

SAVE_AFTER = 55 * 60
CLOSE_AFTER = 60 * 60
#: A wrap-up that nobody waits for is ended after this time.
WRAP_LIMIT = 10 * 60
_TICK = 5
_INTERRUPT_AGAIN = 0.5

EPISODE_WRITES = {"mcp__munnin__create_episode", "mcp__munnin__prepend_episode_entry"}
WRAP_PROMPT = (
    "Wrap up now, because this session is about to be closed: read Munnin's `wrap-up` procedure "
    'with mcp__munnin__read_procedure(name="wrap-up") and follow it without asking anything. Save '
    "memory only. Do not commit, push or change any file."
)
NOBODY = "Nobody is here to answer. Go on without it, and save what you can."


@dataclass(frozen=True)
class Start:
    """What it takes to open a worker."""

    argv: list[str]
    folder: str
    env: dict[str, str]
    session_ref: str
    kind: str
    task: str = ""
    model: str | None = None
    effort: str | None = None
    unsaved: bool = False


def _nothing() -> None:
    pass


class Keeper:
    def __init__(
        self,
        worker: OpenWorker,
        start: Start,
        *,
        now: Callable[[], float] = time.time,
        open_claude: Callable[..., OpenClaude] = OpenClaude,
        save_after: float = SAVE_AFTER,
        close_after: float = CLOSE_AFTER,
        wrap_limit: float = WRAP_LIMIT,
    ) -> None:
        self._changed = threading.Condition(threading.RLock())
        self._start = start
        self._now = now
        self._save_after, self._close_after, self._wrap_limit = save_after, close_after, wrap_limit
        self._outcomes: list[dict] = []
        self._waiting = 0
        self._undelivered: dict | None = None
        self._question: Question | None = None
        self._reply: Reply | None = None
        self._wrapping_since: float | None = None
        self._has_tried_to_save = False
        self._end: str | None = None
        self.finished = threading.Event()
        self.worker = replace(worker, unsaved=start.unsaved, last_work=now())
        self._publish()
        self._claude = open_claude(start.argv, cwd=start.folder, env=start.env, listener=self)

    # --- requests -------------------------------------------------------------------------

    def handle(self, request: dict) -> tuple[dict, Callable[[], None]]:
        action = getattr(self, f"_on_{request.get('do')}", None)
        if action is None:
            return {"event": "refused", "text": f"unknown request {request.get('do')!r}"}, _nothing
        try:
            answer = action(request)
        except ClaudeClosed:
            answer = self._ended_answer()
        answer = {**answer, "session_ref": self.worker.session_ref}
        return answer, lambda: self._keep_undelivered(answer)

    def _on_turn(self, request: dict) -> dict:
        with self._changed:
            if self._end is not None:
                return self._ended_answer()
            if self._is_busy:
                if not request.get("interrupt"):
                    return self._busy()
                self._interrupt()
            earlier, self._undelivered = self._undelivered, None
            answer = self._work(request["prompt"], request.get("task") or self.worker.task)
        if earlier and answer["event"] in ("reply", "question"):
            answer = {**answer, "earlier": earlier.get("text", "")}
        return answer

    def _on_new_session(self, request: dict) -> dict:
        """Put the conversation away and start an empty one in the same Claude."""
        with self._changed:
            if self._end is not None:
                return self._ended_answer()
            if self._is_busy:
                return self._busy()
            self._undelivered = None
            before = self.worker.session_ref
            self._set(state="working")
            answer = self._await(lambda: self._claude.send("/clear"))
            if answer["event"] == "reply" and self.worker.session_ref == before:
                return {"event": "refused", "text": "Claude did not start a new session"}
            self._set(task="")
            return answer

    def _on_answer(self, request: dict) -> dict:
        with self._changed:
            question = self._question
            if question is None:
                return {"event": "refused", "text": "this worker has not asked anything"}
            self._question = None
            self._set(state="working", question=None, with_user=False)
            if request.get("allow"):
                if question.offers or request.get("extra"):
                    self._set(has_extra=True)
                return self._await(lambda: self._claude.allow(question))
            reason = request.get("reason") or "This was not allowed. Go on without it."
            return self._await(lambda: self._claude.deny(question, reason))

    def _on_wait(self, request: dict) -> dict:
        with self._changed:
            if self._undelivered is not None:
                answer, self._undelivered = self._undelivered, None
                return answer
            if self._end is not None:
                return self._ended_answer()
            if self._question is not None:
                return self._asked_answer(self._question)
            if not self._is_busy:
                return {"event": "idle", "text": "this worker has nothing to do"}
            return self._await(_nothing)

    def _on_stop(self, request: dict) -> dict:
        with self._changed:
            if not self._is_busy:
                return {"event": "idle", "text": "this worker was not working"}
            return self._interrupt()

    def _on_with_user(self, request: dict) -> dict:
        with self._changed:
            if self._question is None:
                return {"event": "refused", "text": "this worker has not asked anything"}
            self._set(with_user=True)
            return {"event": "done"}

    def _on_save(self, request: dict) -> dict:
        with self._changed:
            if self._is_busy:
                return self._busy()
            return self._wrap()

    def _on_close(self, request: dict) -> dict:
        with self._changed:
            if self._is_busy:
                return self._busy()
            if request.get("save", True) and self.worker.unsaved:
                answer = self._wrap()
                if answer["event"] != "saved":
                    return answer
            self._shut("closed")
            return {"event": "closed", "unsaved": self.worker.unsaved}

    def _on_kill(self, request: dict) -> dict:
        with self._changed:
            self._set(state="closing")
            self._end = "killed"
            self._claude.kill()
            self._add({"event": "ended", "text": "this worker was stopped by the user"})
            self._leave()
            return {"event": "closed", "unsaved": self.worker.unsaved}

    # --- one turn -------------------------------------------------------------------------

    @property
    def _is_busy(self) -> bool:
        return self.worker.state in ("working", "asking")

    def _begin(self, task: str | None = None) -> None:
        self._has_tried_to_save = False
        changes = {} if task is None else {"task": task}
        self._set(state="working", **changes)

    def _work(self, prompt: str, task: str) -> dict:
        self._begin(task)
        return self._await(lambda: self._claude.send(prompt))

    def _await(self, act: Callable[[], None], again_after: float | None = None) -> dict:
        """Do something and wait for the outcome after it."""
        number = len(self._outcomes)
        self._waiting += 1
        try:
            act()
            while not self._changed.wait_for(lambda: len(self._outcomes) > number, again_after):
                act()
        finally:
            self._waiting -= 1
        return self._outcomes[number]

    def _interrupt(self) -> dict:
        self._question = None
        self._set(question=None, with_user=False)
        # Claude ignores an interrupt that comes before it has begun, so it is repeated.
        return self._await(self._claude.interrupt, again_after=_INTERRUPT_AGAIN)

    def _wrap(self) -> dict:
        self._wrapping_since = self._now()
        self._set(state="working")
        answer = self._await(lambda: self._claude.send(WRAP_PROMPT))
        if answer["event"] != "reply":
            return answer
        if self.worker.unsaved:
            return {"event": "not_saved", "text": answer["text"]}
        return {"event": "saved", "text": answer["text"]}

    def _busy(self) -> dict:
        doing = "waits for an answer" if self.worker.state == "asking" else "is working"
        return {"event": "busy", "text": f"this worker {doing}: {self.worker.task or 'no title'}"}

    # --- Claude's words ---------------------------------------------------------------------

    def busy(self) -> None:
        with self._changed:
            # A command that went to the background has ended, and Claude goes on by itself.
            if self.worker.state == "waiting" and self._end is None:
                self._set(state="working")

    def replied(self, reply: Reply) -> None:
        with self._changed:
            self._question = None
            changes: dict = {"state": "waiting", "question": None, "with_user": False}
            if reply.session_ref:
                changes["session_ref"] = reply.session_ref
            if self._wrapping_since is None:
                changes["last_work"] = self._now()
                # Only an agent has a memory that its work could be missing from.
                is_new = self.worker.kind == "ask" and not reply.is_error
                changes["unsaved"] = self.worker.unsaved or is_new
            elif not reply.is_error and EPISODE_WRITES.intersection(reply.done):
                changes["unsaved"] = False
            self._wrapping_since = None
            self._set(**changes)
            if reply.was_interrupted:
                self._add({"event": "interrupted", "text": "this worker was interrupted"})
            else:
                self._add({"event": "reply", "text": reply.text, "is_error": reply.is_error})

    def asked(self, question: Question) -> None:
        if question.is_routine:
            with suppress(ClaudeClosed):
                self._claude.allow(question)
            return
        with self._changed:
            if self._wrapping_since is not None and self._has_tried_to_save:
                with suppress(ClaudeClosed):
                    self._claude.deny(question, NOBODY)
                return
            self._question = question
            text = {"text": question.describe(), "reason": question.reason}
            self._set(state="asking", question=text, last_work=self._now())
            self._add(self._asked_answer(question))

    def withdrawn(self, request_id: str) -> None:
        with self._changed:
            if self._question is not None and self._question.request_id == request_id:
                self._question = None
                self._set(state="working", question=None, with_user=False)

    def ended(self, detail: str) -> None:
        with self._changed:
            if self._end is not None:
                return
            self._end = detail
            self._add({"event": "ended", "text": f"Claude has ended: {detail}"})
            self._leave()

    # --- the hour ---------------------------------------------------------------------------

    def tick(self) -> None:
        """Save and close a worker that nobody has used. Called every few seconds."""
        with self._changed:
            if self._end is not None:
                return
            if self._wrapping_since is not None and self._has_tried_to_save:
                if self._now() - self._wrapping_since > self._wrap_limit:
                    self._shut("closed")
                return
            if self.worker.state != "waiting":
                return
            idle = self._now() - self.worker.last_work
            if idle >= self._close_after:
                self._shut("closed")
            elif idle >= self._save_after and not self._has_tried_to_save:
                if not self.worker.unsaved:
                    return
                self._has_tried_to_save = True
                threading.Thread(target=self._save_and_close, daemon=True).start()

    def _save_and_close(self) -> None:
        with self._changed:
            if self._is_busy or self._end is not None:
                return
            try:
                answer = self._wrap()
            except ClaudeClosed:
                return
            if answer["event"] == "saved":
                self._shut("closed")

    # --- the end ----------------------------------------------------------------------------

    def _shut(self, why: str) -> None:
        self._end = why
        self._set(state="closing")
        self._claude.close()
        self._add({"event": "ended", "text": f"this worker was {why}"})
        self._leave()

    def _leave(self) -> None:
        records.remove_open(self.worker.keeper)
        self.finished.set()

    def _ended_answer(self) -> dict:
        ends = [outcome for outcome in self._outcomes if outcome["event"] == "ended"]
        return ends[-1] if ends else {"event": "ended", "text": "Claude has ended"}

    @staticmethod
    def _asked_answer(question: Question) -> dict:
        return {
            "event": "question",
            "text": question.describe(),
            "reason": question.reason,
            "folders": list(question.folders),
        }

    # --- keeping others informed --------------------------------------------------------------

    def _add(self, outcome: dict) -> None:
        self._outcomes.append(outcome)
        if self._waiting == 0 and outcome["event"] == "reply":
            self._undelivered = outcome
        self._changed.notify_all()

    def _keep_undelivered(self, answer: dict) -> None:
        with self._changed:
            if answer.get("event") == "reply":
                self._undelivered = answer

    def _set(self, **changes) -> None:
        self.worker = replace(self.worker, **changes)
        self._publish()

    def _publish(self) -> None:
        worker, start = self.worker, self._start
        # A file that cannot be written now is written with the next change.
        with suppress(OSError):
            if self._end is None or worker.state == "closing":
                records.write_open(worker)
            records.write_known(
                KnownWorker(
                    session_ref=worker.session_ref,
                    folder=worker.folder,
                    kind=worker.kind,
                    task=worker.task,
                    unsaved=worker.unsaved,
                    model=start.model,
                    effort=start.effort,
                    last_work=worker.last_work,
                )
            )


def run_clock(keeper: Keeper, show: Callable[[], None] = _nothing) -> None:
    """``show`` keeps the tray icon there, which may have been ended by the user."""
    show()
    while not keeper.finished.wait(_TICK):
        keeper.tick()
        show()
