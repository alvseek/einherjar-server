"""A keeper: the states of one open worker, and what may be asked of it in each.

Requests come on threads of their own and Claude's words on another, so every change happens under
one lock. What a turn leads to is an *outcome*: a reply, a question, or an end. Outcomes are
numbered, and whoever waits gets the first one after the moment they began to wait.

Claude can ask several questions at once. They stand in a line, and only the first is shown. An
answer names the question it is meant for and is refused when that one is not shown any more, so
that a yes never passes on to a question that nobody saw.

The user can talk to the worker too, see ``talk.py``. An outcome belongs to whoever began its turn.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from einherjar_cli.keeper import records, temporary
from einherjar_cli.keeper.asking import also_allowed
from einherjar_cli.keeper.claude import ClaudeClosed, OpenClaude, Question, Reply
from einherjar_cli.keeper.gate import Gate
from einherjar_cli.keeper.reading import last_said
from einherjar_cli.keeper.records import KnownWorker, OpenWorker
from einherjar_cli.keeper.repository import SHELL_TOOLS, Repositories, is_held, native
from einherjar_cli.keeper.scripts import Look
from einherjar_cli.keeper.talk import (
    CALLER,
    NO_TOOLS,
    NOTE,
    USER,
    USER_INTERRUPTED,
    WithUser,
)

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
#: What a worker does when somebody closes it. Closing it approves the push of its own work.
PROJECT_PROMPT = (
    "Wrap up now, because the user is closing this session. Closing it approves that you commit "
    "and push your own work, and nothing else. Read Hermod's `project-wrap-up` procedure with "
    'mcp__hermod__read_procedure(name="project-wrap-up", argument="agent") and follow it in the '
    "mode `agent`, without asking anything.\n"
    "- Commit only files that you changed yourself. Leave every other changed file as it is, also "
    "one you are not sure about, and name it in your report.\n"
    '- Push with `git -C "<full path of the repository>" push <remote> <current branch>`, as a '
    "command of its own. Any other push goes to the user as a question. No force, no tags, no "
    "deploy, no release.\n"
    "- When a push fails, do not pull, merge, rebase or try another way. Report it.\n"
    "- Begin your last reply with `Wrap-up complete`, or with `WRAP-UP INCOMPLETE` when anything "
    "of your own is not saved, committed or pushed.\n"
    "The repositories in your folder:\n"
)
NOT_IN_GIT = (
    "It would replace a file that Git does not have as it is now, and this worker did not make it"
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
    unwrapped: bool = False
    #: When this session was first opened. 0: now.
    opened: float = 0.0
    #: It runs from a definition, whose limits allow no wrap-up of a project.
    is_limited: bool = False
    agent: str | None = None
    platform: str = "claude"
    #: Its own folder for temporary files. Empty: it has none.
    temp: str = ""
    #: The last words it got were the user's own.
    user_spoke: bool = False
    #: As in ``OpenWorker``.
    caller: str | None = None
    #: A cheap model looks at a script file before a command runs it.
    checks_scripts: bool = True


@dataclass(frozen=True)
class Wrap:
    """A wrap-up that runs."""

    since: float
    #: Nobody waits for it: the hour has passed.
    is_alone: bool = False
    #: Where it may push. ``None``: it saves memory only.
    repositories: Repositories | None = None


def _nothing() -> None:
    pass


class Keeper(WithUser):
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
        super().__init__()
        self._changed = threading.Condition(threading.RLock())
        self._start = start
        self._now = now
        self._save_after, self._close_after, self._wrap_limit = save_after, close_after, wrap_limit
        self._outcomes: list[dict] = []
        #: Whose each outcome is.
        self._owners: list[str] = []
        #: How many wait for an outcome of the caller. Whoever interrupts waits for any end.
        self._waiting = 0
        self._undelivered: dict | None = None
        #: Every open question, in the order they came.
        self._questions: list[Question] = []
        #: The one that people see, and the only one that can be answered.
        self._shown: Question | None = None
        self._is_interrupting = False
        self._reply: Reply | None = None
        self._wrap: Wrap | None = None
        #: How the wrap-up of the project ended, until somebody has looked at it.
        self._report: Reply | None = None
        self._has_tried_to_save = False
        #: Files that this worker made, or changed when Git had them.
        self._own_files: set[str] = set()
        self._end: str | None = None
        self.finished = threading.Event()
        #: What the files say.
        self._written: OpenWorker | None = None
        self.worker = replace(
            worker,
            unsaved=start.unsaved,
            unwrapped=start.unwrapped,
            user_spoke=start.user_spoke,
            caller=start.caller,
            opened=start.opened or now(),
            last_work=now(),
        )
        self._publish()
        if start.temp:
            temporary.make(start.temp)
        # A worker with a definition never asks: that is its limit.
        gate = None if start.is_limited else Gate(self._look() if start.checks_scripts else None)
        self._claude = open_claude(
            start.argv, cwd=start.folder, env=start.env, listener=self, through=gate
        )

    def _look(self) -> Look:
        """With the same Claude Code and the same sign-in as the worker's."""
        argv = self._start.argv
        program = argv[: next((n for n, each in enumerate(argv) if each[:1] == "-"), len(argv))]
        folders = [each for each in (self._start.folder, self._start.temp) if each]
        return Look(program, self._start.env, folders, lambda: self.worker.task)

    @property
    def claude_home(self) -> Path:
        """Where this Claude keeps its conversations."""
        return Path(self._start.env.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")

    def _said_before(self) -> str:
        """The last thing it said before this keeper opened it."""
        with suppress(OSError):
            return last_said(self.claude_home, self.worker.session_ref)
        return ""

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
            self._wait_for_note()
            if self._end is not None:
                return self._ended_answer()
            if refusal := self._refuse_caller():
                return refusal
            if self._is_busy:
                if not request.get("interrupt"):
                    return self._busy()
                self._interrupt()
            caller = request.get("caller") or ""
            if self.worker.caller not in (None, caller):
                caller = ""
            self._set(caller=caller)
            earlier, self._undelivered = self._undelivered, None
            prompt = self._of_caller(request["prompt"])
            answer = self._work(prompt, request.get("task") or self.worker.task)
        if earlier and answer["event"] in ("reply", "question"):
            answer = {**answer, "earlier": earlier.get("text", "")}
        return answer

    def _on_new_session(self, request: dict) -> dict:
        """Put the conversation away and start an empty one in the same Claude."""
        with self._changed:
            self._wait_for_note()
            if self._end is not None:
                return self._ended_answer()
            if self._talk is not None or self._is_busy:
                return self._refuse_caller() or self._busy()
            self._undelivered = self._cached = None
            before = self.worker.session_ref
            self._turn_begins(CALLER)
            self._set(state="working")
            answer = self._await(lambda: self._claude.send("/clear"), of=CALLER)
            if answer["event"] == "reply" and self.worker.session_ref == before:
                return {"event": "refused", "text": "Claude did not start a new session"}
            self._set(task="", user_spoke=False, caller=None)
            return answer

    def _on_answer(self, request: dict) -> dict:
        with self._changed:
            if refusal := self._refuse_caller():
                return refusal
            question = self._shown
            if question is None or request.get("question") != question.id:
                return self._refuse_answer(request.get("question"))

            def decide() -> None:
                self._questions.remove(question)
                if request.get("allow"):
                    if question.offers or request.get("extra"):
                        self._set(has_extra=True)
                    self._claude.allow(question)
                else:
                    reason = request.get("reason") or "This was not allowed. Go on without it."
                    self._claude.deny(question, reason)
                self._show_first()

            if self._owner != CALLER:
                # What runs now has no reply for the caller, so waiting for one would never end.
                decide()
                if self._shown is not None:
                    return self._asked_answer(self._shown)
                doing = "began this turn" if self._owner == USER else "gets a note of a talk now"
                text = f"answered. The user {doing}, so its reply is not for you"
                return {"event": "answered", "text": text}
            # With another question in line, that is the outcome, and it is there at once.
            return self._await(decide, of=CALLER)

    def _on_wait(self, request: dict) -> dict:
        with self._changed:
            if self._undelivered is not None:
                answer, self._undelivered = self._undelivered, None
                return answer
            if self._end is not None:
                return self._ended_answer()
            if self._talk is not None:
                if self._owner == CALLER and self._is_busy:
                    return self._await(_nothing, of=CALLER)
                return self._refuse_caller()
            if self._shown is not None:
                return self._asked_answer(self._shown)
            if not self._is_busy:
                return {"event": "idle", "text": "this worker has nothing to do"}
            if self._owner == CALLER:
                return self._await(_nothing, of=CALLER)
            outcome = self._await(_nothing)
            if outcome["event"] == "question":
                return outcome
            return {"event": "idle", "text": "what the user began has ended"}

    def _on_question(self, request: dict) -> dict:
        """The question that is shown, for whoever only wants to see it."""
        with self._changed:
            if self._shown is None:
                return {"event": "idle", "text": "this worker has no open question"}
            return self._asked_answer(self._shown)

    def _on_stop(self, request: dict) -> dict:
        with self._changed:
            if not self._is_busy:
                return {"event": "idle", "text": "this worker was not working"}
            if self._talk is not None:
                # Whoever stops it wants it to rest.
                self._give_back(self._talk, "The agent was stopped before it got these words.")
            outcome = self._interrupt()
            if outcome["event"] == "reply":
                # It was faster. Whoever stops it did not begin it, and gets none of its words.
                return {"event": "idle", "text": "this worker had just finished"}
            return outcome

    def _on_with_user(self, request: dict) -> dict:
        with self._changed:
            if refusal := self._refuse_caller():
                return refusal
            if self._shown is None or request.get("question") != self._shown.id:
                return self._refuse_answer(request.get("question"))
            self._set(with_user=True)
            return {"event": "done"}

    def _on_save(self, request: dict) -> dict:
        with self._changed:
            self._wait_for_note()
            if self._talk is not None or self._is_busy:
                return self._refuse_caller() or self._busy()
            return self._save()

    def _on_close(self, request: dict) -> dict:
        with self._changed:
            self._wait_for_note()
            if self._talk is not None or self._is_busy:
                return self._refuse_caller() or self._busy()
            report = ""
            if request.get("save", True):
                answer = self._wrap_up()
                if answer["event"] != "saved":
                    return answer
                report = answer["text"]
            self._shut("closed")
            return self._closed_answer(report)

    def _on_kill(self, request: dict) -> dict:
        with self._changed:
            self._set(state="closing")
            self._end = "killed"
            self._claude.kill()
            self._look_what_is_left()
            self._add({"event": "ended", "text": "this worker was stopped by the user"}, CALLER)
            self._leave()
            return self._closed_answer()

    # --- one turn -------------------------------------------------------------------------

    @property
    def _is_busy(self) -> bool:
        return self.worker.state in ("working", "asking")

    def _begin(self, owner: str, **changes) -> None:
        self._has_tried_to_save = False
        self._report = None
        self._turn_begins(owner)
        self._show_first(**changes)

    def _work(self, prompt: str, task: str) -> dict:
        self._begin(CALLER, task=task)
        return self._await(lambda: self._claude.send(prompt), of=CALLER)

    def _await(
        self, act: Callable[[], None], again_after: float | None = None, of: str | None = None
    ) -> dict:
        """Do something and wait for the outcome after it, or for the one that is ``of`` somebody.

        The end of the worker is everybody's.
        """
        number = len(self._outcomes)

        def found() -> dict | None:
            for outcome, owner in zip(self._outcomes[number:], self._owners[number:], strict=True):
                if of in (None, owner) or outcome["event"] == "ended":
                    return outcome
            return None

        self._waiting += of == CALLER
        try:
            act()
            while (outcome := self._changed.wait_for(found, again_after)) is None:
                act()
        finally:
            self._waiting -= of == CALLER
        return outcome

    def _interrupt(self) -> dict:
        # Claude takes back its questions one after the other. None is shown meanwhile.
        self._is_interrupting = True
        self._show_first()
        # Claude ignores an interrupt that comes before it has begun, so it is repeated.
        return self._await(self._claude.interrupt, again_after=_INTERRUPT_AGAIN)

    # --- questions ------------------------------------------------------------------------

    def _show_first(self, state: str = "working", **changes) -> None:
        """Show the question that is first in line. Without one, the worker is in ``state``."""
        first = self._questions[0] if self._questions and not self._is_interrupting else None
        is_new = first is not None and first is not self._shown
        is_other = first is not self._shown
        if first is None:
            changes.update(state=state, question=None, with_user=False)
        else:
            asked = {"id": first.id, "text": first.describe(), "reason": first.reason}
            changes.update(state="asking", question={**asked, "more": len(self._questions) - 1})
            if is_new:
                # With nobody else to ask, what the user began is still for the user.
                is_users = self._asker == USER and self._talk is None
                changes.update(with_user=is_users, last_work=self._now())
        self._shown = first
        self._set(**changes)
        if is_other and self._talk is not None:
            self._tell_question()
        elif is_new:
            self._add(self._asked_answer(first), self._asker)

    def _refuse_answer(self, named: str | None) -> dict:
        if self._shown is None:
            text = "this worker has no open question"
        elif named:
            text = f"{named!r} is not the question it asks now"
        else:
            text = "an answer has to name its question"
        ref = self.worker.session_ref
        return {
            "event": "refused",
            "text": f"nothing was answered: {text}. See what it asks: einherjar wait {ref}",
        }

    def _send_wrap(self, prompt: str, **how) -> dict:
        self._wrap = Wrap(self._now(), **how)
        self._turn_begins(CALLER)
        self._set(state="working")
        return self._await(lambda: self._claude.send(prompt), of=CALLER)

    def _wrap_up(self) -> dict:
        """What a worker owes before somebody closes it."""
        if self.worker.kind != "ask":
            return {"event": "saved", "text": ""}
        repositories = None if self._start.is_limited else self._repositories()
        if repositories is None or not repositories.roots:
            return self._save() if self.worker.unsaved else {"event": "saved", "text": ""}
        if not self.worker.unsaved and not self.worker.unwrapped:
            return {"event": "saved", "text": ""}
        # It is there already when the wrap-up had a question, which ended the first try to close.
        if self._report is None:
            named = "".join(f"- {root.as_posix()}\n" for root in repositories.roots)
            answer = self._send_wrap(PROJECT_PROMPT + named, repositories=repositories)
            if answer["event"] != "reply":
                return answer
        report, self._report = self._report, None
        if self.worker.unsaved:
            return {"event": "not_saved", "text": report.text}
        problem = self._problem_of(report, repositories)
        if problem:
            return {"event": "not_pushed", "text": f"{problem}\n\n{report.text}"}
        self._set(unwrapped=False)
        return {"event": "saved", "text": report.text}

    def _problem_of(self, report: Reply, repositories: Repositories) -> str:
        """Its word is not enough: a commit that no remote has counts, whatever it says."""
        unpushed = repositories.unpushed(self.worker.opened)
        if unpushed:
            return unpushed
        words = re.findall(r"wrap-up (complete|incomplete)", report.text or "", re.IGNORECASE)
        if report.is_error or not words or "incomplete" in map(str.lower, words):
            return "the worker does not report its wrap-up as complete"
        return ""

    def _repositories(self) -> Repositories:
        return Repositories(self.worker.folder, self._start.env)

    def _save(self, is_alone: bool = False) -> dict:
        """Memory only."""
        answer = self._send_wrap(WRAP_PROMPT, is_alone=is_alone)
        if answer["event"] != "reply":
            return answer
        if self.worker.unsaved:
            return {"event": "not_saved", "text": answer["text"]}
        return {"event": "saved", "text": answer["text"]}

    def _busy(self) -> dict:
        doing = "waits for an answer" if self.worker.state == "asking" else "is working"
        task = "what the user asked" if self._owner == USER else self.worker.task or "no title"
        return {"event": "busy", "text": f"this worker {doing}: {task}"}

    # --- Claude's words ---------------------------------------------------------------------

    def heard(self, unfinished: tuple[str, ...]) -> None:
        # The clock writes it: a file for every word would be too many.
        with self._changed:
            self.worker = replace(self.worker, last_sign=self._now(), unfinished=unfinished)

    def busy(self) -> None:
        with self._changed:
            # A command that went to the background has ended, and Claude goes on by itself.
            if self.worker.state == "waiting" and self._end is None:
                self._turn_begins()
                self._set(state="working")

    def replied(self, reply: Reply) -> None:
        with self._changed:
            self._tell_end(reply)
            self._is_interrupting = False
            is_of_user, self._user_interrupts = self._user_interrupts, False
            # A subagent in the background goes on, and what it asks stays open. Claude takes the
            # question back itself when that subagent was stopped too.
            self._questions = [each for each in self._questions if each.is_of_subagent]
            changes: dict = {}
            if reply.session_ref:
                changes["session_ref"] = reply.session_ref
            wrap, self._wrap = self._wrap, None
            owner = self._owner
            if owner == NOTE:
                self._end_note(reply)
            elif wrap is None:
                changes["last_work"] = self._now()
                # Only an agent has a memory that its work could be missing from.
                is_new = self.worker.kind == "ask" and not reply.is_error
                changes["unsaved"] = self.worker.unsaved or is_new
                changes["unwrapped"] = self.worker.unwrapped or is_new
            elif not reply.is_error and EPISODE_WRITES.intersection(reply.done):
                changes["unsaved"] = False
            if wrap is not None and wrap.repositories is not None and not reply.was_interrupted:
                self._report = reply
            if reply.was_interrupted:
                text = USER_INTERRUPTED if is_of_user else "this worker was interrupted"
                self._add({"event": "interrupted", "text": text}, owner)
            else:
                outcome = {"event": "reply", "text": reply.text, "is_error": reply.is_error}
                self._add(outcome, owner)
            self._show_first("waiting", **changes)
            self._write_note()
            self._deliver()

    def asked(self, question: Question) -> None:
        with self._changed:
            if self._owner == NOTE and self._is_busy and not question.is_of_subagent:
                with suppress(ClaudeClosed):
                    self._claude.deny(question, NO_TOOLS)
                return
        if question.is_routine and self._would_lose_work(question):
            # Only this once: what Claude offers to remember would free every later one.
            question = replace(question, is_routine=False, offers=(), reason=NOT_IN_GIT)
        if question.is_routine:
            with suppress(ClaudeClosed):
                self._claude.allow(question)
            return
        wrap = self._wrap
        if wrap is not None and wrap.repositories is not None and question.tool in SHELL_TOOLS:
            if wrap.repositories.is_own_push(str(question.input.get("command", ""))):
                with suppress(ClaudeClosed):
                    # For this one push: nothing that Claude offers to remember goes back.
                    self._claude.allow(replace(question, offers=()))
                return
        with self._changed:
            if self._wrap is not None and self._wrap.is_alone and self._talk is None:
                with suppress(ClaudeClosed):
                    self._claude.deny(question, NOBODY)
                return
            self._questions.append(question)
            self._show_first()

    def _would_lose_work(self, question: Question) -> bool:
        """Whether this replaces a file that the worker did not make and that Git does not have.

        Claude Code never judges a change of a file in the worker's folder, so nobody else looks.
        A file that the worker changed when nothing could be lost is its own from then on.
        """
        name = question.input.get("file_path") or ""
        if question.tool not in ("Write", "Edit") or not name:
            return False
        path = Path(self._start.folder) / native(name)
        key = os.path.normcase(os.path.realpath(path))
        temp = self._start.temp and Path(os.path.realpath(self._start.temp))
        if key in self._own_files or temp and temp in Path(os.path.realpath(path)).parents:
            return False
        if not path.exists() or is_held(path, self._start.env):
            self._own_files.add(key)
            return False
        return question.tool == "Write"

    def withdrawn(self, request_id: str) -> None:
        with self._changed:
            left = [each for each in self._questions if each.request_id != request_id]
            if len(left) < len(self._questions):
                self._questions = left
                self._show_first()

    def ended(self, detail: str) -> None:
        with self._changed:
            if self._end is not None:
                return
            self._end = detail
            self._add({"event": "ended", "text": f"Claude has ended: {detail}"}, CALLER)
            self._leave()

    # --- the hour ---------------------------------------------------------------------------

    def tick(self) -> None:
        """Save and close a worker that nobody has used. Called every few seconds."""
        with self._changed:
            if self._end is not None:
                return
            if self.worker is not self._written:
                self._publish()
            if self._talk is not None:
                return  # Nobody closes it under the user.
            if self._wrap is not None and self._wrap.is_alone:
                if self._now() - self._wrap.since > self._wrap_limit:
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
                answer = self._save(is_alone=True)
            except ClaudeClosed:
                return
            if answer["event"] == "saved" and self._talk is None and not self._is_busy:
                self._shut("closed")

    # --- the end ----------------------------------------------------------------------------

    def _shut(self, why: str) -> None:
        self._end = why
        self._set(state="closing")
        self._claude.close()
        self._look_what_is_left()
        self._add({"event": "ended", "text": f"this worker was {why}"}, CALLER)
        self._leave()

    def _look_what_is_left(self) -> None:
        """Kept with the session, so that files left behind are seen after it has closed."""
        if self.worker.kind == "ask":
            self._set(left=self._repositories().left())

    def _closed_answer(self, report: str = "") -> dict:
        more = {"left": self.worker.left, "report": report}
        told = {name: text for name, text in more.items() if text}
        return {"event": "closed", "unsaved": self.worker.unsaved, **told}

    def _leave(self) -> None:
        # Before its file goes: whoever is with it hears it from here first.
        self._end_talk("This agent has closed.")
        records.remove_open(self.worker.keeper)
        self.finished.set()

    def _ended_answer(self) -> dict:
        ends = [outcome for outcome in self._outcomes if outcome["event"] == "ended"]
        return ends[-1] if ends else {"event": "ended", "text": "Claude has ended"}

    def _asked_answer(self, question: Question) -> dict:
        return {
            "event": "question",
            "id": question.id,
            "more": len(self._questions) - 1,
            "text": question.whole(),
            "reason": question.reason,
            "folders": list(question.folders),
            "also": also_allowed(question.offers),
        }

    # --- keeping others informed --------------------------------------------------------------

    def _add(self, outcome: dict, owner: str) -> None:
        self._outcomes.append(outcome)
        self._owners.append(owner)
        if self._waiting == 0 and outcome["event"] == "reply" and owner == CALLER:
            self._undelivered = outcome
        self._changed.notify_all()

    def _keep_undelivered(self, answer: dict) -> None:
        with self._changed:
            if answer.get("event") == "reply":
                self._undelivered = answer

    def _set(self, **changes) -> None:
        if changes.get("state") == "working" and self.worker.state != "working":
            # It has just been given something to do, or an answer.
            changes["last_sign"] = self._now()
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
                    agent=worker.agent,
                    platform=worker.platform,
                    unsaved=worker.unsaved,
                    model=start.model,
                    effort=start.effort,
                    last_work=worker.last_work,
                    opened=worker.opened,
                    unwrapped=worker.unwrapped,
                    left=worker.left,
                    claude_home=str(self.claude_home),
                    user_spoke=worker.user_spoke,
                    caller=worker.caller,
                )
            )
            self._written = worker


def run_clock(keeper: Keeper, show: Callable[[], None] = _nothing) -> None:
    """``show`` keeps the tray icon there, which may have been ended by the user."""
    show()
    while not keeper.finished.wait(_TICK):
        keeper.tick()
        show()
