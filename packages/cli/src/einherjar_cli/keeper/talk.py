"""The user talks to an open worker themselves, through a program that holds a ``link.Line`` to it.

The messages are those of ``tests/agent-connector.yaml``, without the agent's id. They have joined
the worker as long as that connection holds: when the program ends or crashes, it breaks, and the
worker belongs to the agent that started it again.

A turn belongs to whoever began it. The agent gets the outcome of its own turns only, and while the
user is there it can neither send nor answer anything.
"""

from __future__ import annotations

import threading
import uuid
from contextlib import suppress
from dataclasses import dataclass, field, replace

from einherjar_cli.keeper.claude import ClaudeClosed, Reply
from einherjar_cli.keeper.link import Line

CALLER, USER = "caller", "user"
USER_SPEAKS = "[The user speaks to you directly now, not the agent who started you.]"
CALLER_SPEAKS = "[The agent who started you speaks to you again, not the user.]"
SPOKEN = "[spoken] "
USER_IS_THERE = (
    "the user is talking to this agent now, so nothing was done. Try again later; "
    "`einherjar workers` shows when the user has left"
)
USER_INTERRUPTED = (
    "the user interrupted this and talks to the agent now. What it was doing is not finished"
)
#: The same sign again says only that it goes on.
_AGAIN_AFTER = 1.0


@dataclass(frozen=True)
class Words:
    id: str
    text: str
    is_spoken: bool

    @property
    def is_command(self) -> bool:
        """A command of Claude Code. It has to stand alone, and nobody speaks one."""
        return not self.is_spoken and self.text.startswith("/")

    def __str__(self) -> str:
        return SPOKEN + self.text if self.is_spoken else self.text


@dataclass
class Talk:
    line: Line
    waiting: list[Words] = field(default_factory=list)
    #: Nothing was said yet since they came.
    is_new: bool = True
    has_left: bool = False

    def tell(self, kind: str, **more) -> None:
        self.line.send({"kind": kind, **more})


class WithUser:
    """The part of a keeper that the user reaches. Everything here happens under its lock."""

    def __init__(self) -> None:
        self._talk: Talk | None = None
        #: Who began the turn that runs, or the last one.
        self._owner = CALLER
        #: Counts the turns, so that nothing meant for one reaches the next.
        self._turn = 0
        self._since = 0.0
        #: Words of the user are in this turn.
        self._has_his = False
        self._doing: dict | None = None
        self._doing_at = 0.0
        self._last_said = ""
        #: Words that Claude has not taken yet: their key, whose they are, and their ids.
        self._sent: tuple[str, Talk, list[str]] | None = None
        self._user_interrupts = False

    # --- coming and going -------------------------------------------------------------------

    def talk(self, line: Line) -> None:
        """Serve one connection until it is over."""
        talk = Talk(line)
        earlier = self._last_said or self._said_before()
        if self._join(talk, earlier):
            try:
                for message in line:
                    # What lacks something is not as agreed, and is ignored.
                    with self._changed, suppress(KeyError):
                        if self._talk is talk:
                            self._hear(talk, message)
            finally:
                with self._changed:
                    self._part(talk)
        else:
            line.send(Line.END)
            line.receive(5)

    def _join(self, talk: Talk, earlier: str) -> bool:
        with self._changed:
            refusal = self._why_not()
            if refusal is not None:
                talk.tell("refused", to="join", **refusal)
                return False
            self._talk = talk
            self._set(is_joined=True)
            talk.tell("joined")
            if earlier:
                talk.tell("reply", text=earlier, earlier=True)
            if self._is_busy and not self._is_untaken:
                self._tell_begun(talk)
                if self._doing is not None:
                    talk.tell("work", **self._doing)
            if self._shown is not None:
                self._tell_question()
            return True

    def _why_not(self) -> dict | None:
        if self._end is not None or self.worker.state == "closing":
            return {"code": "closed", "why": "This agent has just closed."}
        if self._talk is not None:
            return {"code": "failed", "why": "Another program talks to this agent already."}
        if self._wrap is not None and not self._wrap.is_alone:
            return {"code": "failed", "why": "This agent is saving its work. Try again soon."}
        return None

    def _part(self, talk: Talk) -> None:
        """They are no longer with it, whether they said so or the connection broke."""
        if self._talk is not talk:
            return
        self._talk, talk.has_left = None, True
        self._give_back(talk, "You left before the agent got these words.")
        self._set(is_joined=False, last_work=self._now())
        if self._shown is not None:
            if self._owner == USER:
                self._set(with_user=True)
            self._add(self._asked_answer(self._shown), self._owner)
        self._let_go(talk)

    def _let_go(self, talk: Talk) -> None:
        """The connection ends once it is known what became of the last words."""
        if talk.has_left and not (self._sent and self._sent[1] is talk):
            talk.line.send(Line.END)

    def _end_talk(self, why: str) -> None:
        """This worker ends. What the program still waits for, it gives back itself."""
        sent, self._sent = self._sent, None
        talk, self._talk = self._talk, None
        if talk is not None:
            talk.tell("left", why=why)
        for each in {id(each): each for each in (talk, sent and sent[1]) if each}.values():
            each.line.send(Line.END)

    def _give_back(self, talk: Talk, why: str) -> None:
        for words in talk.waiting:
            talk.tell("returned", id=words.id, why=why)
        talk.waiting.clear()

    def _refuse_caller(self) -> dict | None:
        return None if self._talk is None else {"event": "busy", "text": USER_IS_THERE}

    # --- what they want -----------------------------------------------------------------------

    def _hear(self, talk: Talk, message: dict) -> None:
        kind = message.get("kind")
        if kind == "say":
            words = Words(message["id"], message["text"], bool(message.get("spoken")))
            self._say(talk, words, message.get("when", "ask"))
        elif kind == "answer":
            self._answer(talk, message)
        elif kind == "stop":
            self._stop_turn(lambda: talk.tell("stopped", id=message["id"], ok=True))
        elif kind == "leave":
            self._part(talk)

    def _say(self, talk: Talk, words: Words, when: str) -> None:
        if self._is_busy and when == "ask":
            state = "asking" if self._shown is not None else "working"
            task = " ".join(self.worker.task.split())
            talk.tell("busy", id=words.id, state=state, task=task)
            return
        talk.waiting.append(words)
        if not self._is_busy:
            self._deliver()
        elif when == "after":
            talk.tell("waiting", id=words.id)
        else:
            self._stop_turn(lambda: None)

    def _deliver(self) -> None:
        """Put what waits into a turn, when the worker is free. A command goes alone."""
        talk = self._talk
        if talk is None or not talk.waiting or self._is_busy or self._end is not None:
            return
        ready = [talk.waiting.pop(0)]
        while talk.waiting and not ready[0].is_command and not talk.waiting[0].is_command:
            ready.append(talk.waiting.pop(0))
        text = "\n\n".join(map(str, ready))
        if talk.is_new and not ready[0].is_command:
            text, talk.is_new = f"{USER_SPEAKS}\n{text}", False
        key = str(uuid.uuid4())
        self._sent = key, talk, [words.id for words in ready]
        self._begin(owner=USER, user_spoke=True)
        with suppress(ClaudeClosed):  # Its end is told by itself.
            self._claude.send(text, key)

    def _answer(self, talk: Talk, message: dict) -> None:
        question = self._shown
        if question is None or message.get("question") != question.id:
            named = {"question": str(message.get("question", ""))}
            why = "That question is no longer open."
            talk.tell("refused", to="answer", code="over", why=why, **named)
            return
        self._questions.remove(question)
        with suppress(ClaudeClosed):
            if message.get("allow") is True:
                # For this one time: nothing that Claude offers to remember goes back.
                self._claude.allow(replace(question, offers=()))
            else:
                reason = message.get("reason") or "The user said no to this. Go on without it."
                self._claude.deny(question, reason)
        self._show_first()

    def _stop_turn(self, done) -> None:
        """Interrupt for them what runs now, and never what comes after it."""
        if not self._is_busy:
            done()
            return
        self._user_interrupts, turn = True, self._turn

        def stop() -> None:
            with self._changed, suppress(ClaudeClosed):
                if self._is_busy and self._turn == turn:
                    self._interrupt()
                done()

        threading.Thread(target=stop, daemon=True).start()

    # --- what they hear -----------------------------------------------------------------------

    def _turn_begins(self, owner: str | None = None) -> None:
        """``owner`` is left out when the worker goes on by itself: then the last one keeps it."""
        self._owner = owner or self._owner
        self._turn += 1
        self._since, self._doing, self._has_his = self._now(), None, False
        if self._talk is not None and not self._is_untaken:
            self._tell_begun(self._talk)

    @property
    def _is_untaken(self) -> bool:
        """The turn that begins is known only from words that Claude has not confirmed."""
        return self._sent is not None

    def _tell_begun(self, talk: Talk) -> None:
        seconds = round(max(self._now() - self._since, 0), 1)
        talk.tell("work", now="began", seconds=seconds)
        if self._has_his:
            talk.tell("work", now="his")

    def _tell_work(self, now: str, **more) -> None:
        work = {"now": now, **{name: value for name, value in more.items() if value}}
        moment = self._now()
        is_same = work == self._doing and moment - self._doing_at < _AGAIN_AFTER
        if is_same:
            return
        self._doing, self._doing_at = work, moment
        if self._talk is not None:
            self._talk.tell("work", **work)

    def _tell_question(self) -> None:
        if self._talk is None:
            return
        question = self._shown
        self._talk.tell(
            "question",
            question=question
            and {
                "id": question.id,
                "text": question.whole(),
                "whole": True,
                "reason": question.reason,
                "for": "user",
            },
        )

    def _settle(self, is_in: bool = True) -> None:
        """Say what became of the words that were sent last."""
        if self._sent is None:
            return
        (_, talk, ids), self._sent = self._sent, None
        self._has_his = is_in
        for each in ids:
            if is_in:
                talk.tell("arrived", id=each)
            else:
                why = "The agent was interrupted before it got these words."
                talk.tell("returned", id=each, why=why)
        if self._talk is not None:
            self._tell_begun(self._talk)
        self._let_go(talk)

    # --- Claude's words -----------------------------------------------------------------------

    def taken(self, key: str) -> None:
        with self._changed:
            if self._sent is not None and self._sent[0] == key:
                self._settle()

    def said(self, text: str) -> None:
        with self._changed:
            self._settle()
            self._last_said = text
            if self._talk is not None:
                self._talk.tell("reply", text=text)

    def works(self, now: str, name: str | None = None, count: int | None = None) -> None:
        with self._changed:
            if self._is_busy and self._end is None and not self._is_untaken:
                self._tell_work(now, name=name, count=count)

    def _tell_end(self, reply: Reply) -> None:
        """The last words of a turn, when they were not said already, and how it ended."""
        self._settle(is_in=not reply.was_interrupted)
        text = (reply.text or "").strip()
        if text and text != self._last_said and not reply.was_interrupted:
            self.said(text)
        end = "aborted" if reply.was_interrupted else "error" if reply.is_error else "answer"
        self._tell_work("refusal" if reply.is_refusal else end)
        self._doing = None

    def _of_caller(self, prompt: str) -> str:
        """The agent speaks again after the user did."""
        if not self.worker.user_spoke or prompt.startswith("/"):
            return prompt
        self._set(user_spoke=False)
        return f"{CALLER_SPEAKS}\n{prompt}"
