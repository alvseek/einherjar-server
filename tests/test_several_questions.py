"""Several questions open at once: each is shown, and an answer reaches the one that was shown."""

# ruff: noqa: F811 - `keep` is a fixture of test_keeper

from __future__ import annotations

import json
import time

import pytest
from test_keeper import Clock, Later, Saving, keep, until  # noqa: F401 - keep: a fixture
from test_open_claude import REF

from einherjar_cli.keeper import records
from einherjar_cli.keeper.service import CLOSE_AFTER, Keeper


def do(keeper: Keeper, what: str, **request) -> dict:
    """As in the other tests, but a lost question fails the test instead of blocking it."""
    return Later(keeper, what, **request).result()


def turn(keeper: Keeper, prompt: str, **request) -> dict:
    return do(keeper, "turn", prompt=prompt, **request)


def all_open(keeper: Keeper, number: int) -> None:
    """Wait until every question has arrived and is in the worker's file."""

    def is_so() -> bool:
        with keeper._changed:
            return len(keeper._questions) == number

    until(is_so)


def reply_to(keeper: Keeper, asked: dict, allow: bool = True, **more) -> dict:
    """Answer the question that this answer of the keeper showed."""
    return do(keeper, "answer", question=asked.get("id"), allow=allow, **more)


def shown() -> dict | None:
    return records.find_open(REF).question


def test_the_yes_reaches_the_question_that_was_shown(keep) -> None:
    """What happened on 2026-12-29: the first was shown, and the second got the yes."""
    keeper = keep()
    asked = turn(keeper, "several /x/first.png /x/second.png")
    assert asked["text"] == "Read: /x/first.png"
    time.sleep(0.3)  # The second question has arrived, and nobody was told.
    second = reply_to(keeper, asked)
    assert (second["event"], second["text"]) == ("question", "Read: /x/second.png")
    last = reply_to(keeper, second, allow=False)
    assert json.loads(last["text"]) == {"/x/first.png": "allow", "/x/second.png": "deny"}


def test_each_is_shown_in_its_turn_with_the_number_behind_it(keep) -> None:
    keeper = keep()
    asked = turn(keeper, "several /x/1 /x/2 /x/3")
    all_open(keeper, 3)
    seen = []
    for behind in (2, 1, 0):
        assert (shown()["id"], shown()["more"]) == (asked["id"], behind)
        assert do(keeper, "wait")["id"] == asked["id"]
        assert records.find_open(REF).state == "asking"
        seen.append(asked["text"])
        asked = reply_to(keeper, asked)
    assert seen == ["Read: /x/1", "Read: /x/2", "Read: /x/3"]
    assert set(json.loads(asked["text"]).values()) == {"allow"}
    worker = records.find_open(REF)
    assert (worker.state, worker.question) == ("waiting", None)


@pytest.mark.parametrize("allow", [True, False])
def test_the_same_answer_twice_does_not_reach_the_next_one(keep, allow) -> None:
    keeper = keep()
    asked = turn(keeper, "several /x/1 /x/2")
    all_open(keeper, 2)
    second = reply_to(keeper, asked, allow)
    refused = reply_to(keeper, asked, allow)
    assert refused["event"] == "refused"
    assert shown()["id"] == second["id"]
    assert keeper.worker.state == "asking"


@pytest.mark.parametrize("named", [None, "", "not there"])
def test_an_answer_that_names_no_open_question_is_refused(keep, named) -> None:
    keeper = keep()
    asked = turn(keeper, "ask")
    for what in ("answer", "with_user"):
        assert do(keeper, what, question=named, allow=True)["event"] == "refused"
    assert (shown()["id"], keeper.worker.with_user) == (asked["id"], False)
    assert not keeper.worker.has_extra


def test_a_question_behind_the_first_cannot_be_answered_before_it_is_shown(keep) -> None:
    keeper = keep()
    turn(keeper, "several /x/1 /x/2")
    all_open(keeper, 2)
    behind = keeper._questions[1]
    assert do(keeper, "answer", question=behind.id, allow=True)["event"] == "refused"


def test_a_withdrawn_question_makes_room_and_its_yes_goes_nowhere(keep) -> None:
    keeper = keep()
    first = turn(keeper, "withdraw /x/1 /x/2")
    assert do(keeper, "with_user", question=first["id"])["event"] == "done"
    until(lambda: (shown() or {}).get("text") == "Read: /x/2")
    # Nobody has brought the second one to the user yet.
    assert not records.find_open(REF).with_user
    assert reply_to(keeper, first)["event"] == "refused"
    last = reply_to(keeper, do(keeper, "wait"))
    assert json.loads(last["text"]) == {"/x/1": None, "/x/2": "allow"}


def test_a_withdrawn_question_behind_the_first_changes_only_the_number(keep) -> None:
    keeper = keep()
    asked = turn(keeper, "several /x/1 /x/2")
    all_open(keeper, 2)
    do(keeper, "with_user", question=asked["id"])
    keeper.withdrawn("/x/2")
    keeper.withdrawn("unknown")
    assert (shown()["id"], shown()["more"]) == (asked["id"], 0)
    assert records.find_open(REF).with_user


def test_stop_ends_all_questions(keep) -> None:
    keeper = keep()
    asked = turn(keeper, "several /x/1 /x/2 /x/3")
    all_open(keeper, 3)
    assert do(keeper, "stop")["event"] == "interrupted"
    worker = records.find_open(REF)
    assert (worker.state, worker.question, keeper._questions) == ("waiting", None, [])
    assert reply_to(keeper, asked)["event"] == "refused"
    assert turn(keeper, "hello")["text"] == "HELLO"


def test_a_new_instruction_ends_all_questions(keep) -> None:
    keeper = keep()
    old = turn(keeper, "several /x/1 /x/2")
    all_open(keeper, 2)
    new = turn(keeper, "several /x/3 /x/4", interrupt=True)
    assert (new["event"], new["text"]) == ("question", "Read: /x/3")
    assert reply_to(keeper, old)["event"] == "refused"
    assert reply_to(keeper, new)["text"] == "Read: /x/4"


def test_a_question_that_comes_while_it_is_interrupted_is_not_shown(keep) -> None:
    keeper = keep()
    turn(keeper, "several /x/1 /x/2")
    all_open(keeper, 2)
    interrupt, late = keeper._claude.interrupt, keeper._questions[1]

    def interrupted_late() -> None:
        keeper.asked(late)
        assert keeper.worker.question is None
        # On this thread, which holds the lock: the interrupt is on its way.
        answer = keeper.handle({"do": "answer", "question": late.id, "allow": True})[0]
        assert answer["event"] == "refused"
        interrupt()

    keeper._claude.interrupt = interrupted_late
    assert do(keeper, "stop")["event"] == "interrupted"
    assert keeper.worker.state == "waiting"


def test_closing_and_time_leave_a_worker_with_questions_alone(keep) -> None:
    clock = Clock()
    keeper = keep(now=clock)
    asked = turn(keeper, "several /x/1 /x/2")
    all_open(keeper, 2)
    assert do(keeper, "close")["event"] == "busy"
    assert do(keeper, "save")["event"] == "busy"
    second = reply_to(keeper, asked)
    clock.time += CLOSE_AFTER * 5
    keeper.tick()
    assert (records.find_open(REF).state, shown()["id"]) == ("asking", second["id"])


def test_a_wrap_up_by_itself_refuses_every_question(keep) -> None:
    clock = Clock()
    keeper = keep(now=clock, open_claude=Saving("several /x/1 /x/2"))
    turn(keeper, "hello")
    clock.time += 55 * 60
    keeper.tick()
    until(lambda: len(keeper._outcomes) == 2)
    assert set(json.loads(keeper._outcomes[-1]["text"]).values()) == {"deny"}


# --- a subagent in the background asks ---------------------------------------------------------


def test_a_question_from_the_background_outlives_the_reply(keep) -> None:
    keeper = keep()
    turn(keeper, "behind /x/1 hello")
    until(lambda: any(each.get("text") == "HELLO" for each in keeper._outcomes))
    until(lambda: keeper.worker.state == "asking")
    asked = keeper.worker.question
    assert (asked["text"], asked["more"]) == ("Read: /x/1", 0)
    assert turn(keeper, "hello")["event"] == "busy"
    assert do(keeper, "close")["event"] == "busy"
    assert reply_to(keeper, asked)["text"] == "/x/1: allow"
    assert (keeper.worker.state, keeper.worker.question) == ("waiting", None)


def test_stop_ends_a_question_from_the_background_after_the_reply(keep) -> None:
    keeper = keep()
    turn(keeper, "behind /x/1 hello")
    until(lambda: any(each["event"] == "reply" for each in keeper._outcomes))
    until(lambda: keeper.worker.state == "asking")
    # Claude has no turn that could end, so nothing but its answer to the interrupt comes.
    assert do(keeper, "stop")["event"] == "interrupted"
    assert (keeper.worker.state, keeper.worker.question) == ("waiting", None)
    assert turn(keeper, "hello")["text"] == "HELLO"
