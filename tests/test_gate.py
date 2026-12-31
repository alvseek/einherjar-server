"""What Claude Code refuses by itself becomes a question, and an answer holds for one call."""

from __future__ import annotations

import json
import os
import threading

import pytest
from git_repositories import ENV, make
from test_keeper import do, keep, start_of, turn, until  # noqa: F401 - keep is a fixture
from test_talk import Held

from einherjar_cli.keeper import records
from einherjar_cli.keeper.gate import Answer, Gate, why_refused
from einherjar_cli.keeper.service import NOT_IN_GIT, Keeper

PUSH = 'A=pu; B=sh; git "$A$B" origin HEAD'


def refuse(*commands: str) -> str:
    return f"refuse {json.dumps(commands)}"


def test_a_refusal_is_a_question_with_the_whole_command_and_the_reason(keep) -> None:  # noqa: F811
    keeper = keep()
    asked = turn(keeper, refuse(PUSH))
    assert (asked["event"], asked["text"]) == ("question", f"Bash: {PUSH}")
    assert asked["reason"] == "Claude Code's own check stopped this: [Unwanted Actions]"
    assert (asked["folders"], asked["also"]) == ([], [])
    assert records.find_open(keeper.worker.session_ref).state == "asking"


def test_a_yes_holds_for_exactly_this_command_and_once(keep) -> None:  # noqa: F811
    keeper = keep()
    asked = turn(keeper, refuse("rm -r /x", "rm -r /x/y", "rm -r /x", "rm -r /x"))
    other = do(keeper, "answer", question=asked["id"], allow=True)
    # Not what the yes was for, so it is asked for as well.
    assert (other["event"], other["text"]) == ("question", "Bash: rm -r /x/y")
    again = do(keeper, "answer", question=other["id"], allow=False, reason="not that one")
    # The yes was used at the third try, and the fourth asks anew.
    assert (again["event"], again["text"]) == ("question", "Bash: rm -r /x")
    reply = do(keeper, "answer", question=again["id"], allow=True)
    assert json.loads(reply["text"]) == ["again", "again", "ran", "again"]
    assert not keeper.worker.has_extra


def test_a_no_reaches_the_worker_with_its_reason_and_it_goes_on(keep) -> None:  # noqa: F811
    keeper = keep()
    asked = turn(keeper, refuse("stop", "stop"))
    reply = do(keeper, "answer", question=asked["id"], allow=False, reason="They are busy.")
    assert (reply["event"], json.loads(reply["text"])) == ("reply", ["again", "They are busy."])
    assert keeper.worker.state == "waiting"


def test_an_answer_that_was_not_used_ends_with_the_turn(keep) -> None:  # noqa: F811
    keeper = keep()
    asked = turn(keeper, refuse("deploy"))
    assert do(keeper, "answer", question=asked["id"], allow=True)["event"] == "reply"
    assert turn(keeper, refuse("deploy"))["event"] == "question"


def test_an_answer_for_a_helper_ends_with_the_turn_too(keep) -> None:  # noqa: F811
    gate = Gate()
    command = {"command": "deploy"}
    gate.keep("a1", "Bash", command, Answer(is_yes=True))
    gate.forget()
    assert gate.take("a1", "Bash", command) is None


def test_many_refusals_in_a_row_are_as_many_questions(keep) -> None:  # noqa: F811
    keeper = keep()
    answer = turn(keeper, refuse(*(f"push {n}" for n in range(8))))
    for n in range(8):
        assert answer["text"] == f"Bash: push {n}"
        answer = do(keeper, "answer", question=answer["id"], allow=False)
    assert json.loads(answer["text"]) == ["again"] * 8


def test_stop_takes_the_question_back(keep) -> None:  # noqa: F811
    keeper = keep()
    asked = turn(keeper, refuse("push"))
    assert do(keeper, "stop")["event"] == "interrupted"
    assert do(keeper, "answer", question=asked["id"], allow=True)["event"] == "refused"
    assert turn(keeper, "hello")["text"] == "HELLO"


def test_nobody_is_there_to_save_memory_for(keep) -> None:  # noqa: F811
    keeper = keep()
    turn(keeper, "hello")
    keeper._wrap = type("Alone", (), {"is_alone": True, "repositories": None})()
    keeper._begin("caller")
    keeper._claude.send(refuse("push", "push"))
    until(lambda: keeper.worker.state == "waiting")
    assert "Nobody is here" in keeper._outcomes[-1]["text"]


def test_a_worker_with_a_definition_never_asks(tmp_path) -> None:
    pid = os.getpid()
    ids = {"keeper": "k1", "pid": pid, "birth": records.process_birth(pid), "key": ""}
    start = start_of(tmp_path, "spawn", is_limited=True)
    worker = records.OpenWorker(**ids, session_ref="s", folder=str(tmp_path), kind="spawn")
    keeper = Keeper(worker, start)
    try:
        assert json.loads(turn(keeper, refuse("push"))["text"]) == ["refused"]
    finally:
        keeper._claude.kill()


def test_while_the_user_is_there_the_question_is_the_users(keep) -> None:  # noqa: F811
    keeper = keep()
    line = Held()
    talk = threading.Thread(target=keeper.talk, args=(line,), daemon=True)
    talk.start()
    words = refuse("push", "push")
    say = {"kind": "say", "id": "1", "text": words, "spoken": False, "when": "ask"}
    line.heard.put(say)
    until(lambda: any(each["kind"] == "question" for each in line.said))
    question = [each for each in line.said if each["kind"] == "question"][-1]["question"]
    assert (question["text"], question["for"], question["whole"]) == ("Bash: push", "user", True)
    assert do(keeper, "answer", question=question["id"], allow=True)["event"] == "busy"
    line.heard.put({"kind": "answer", "question": question["id"], "allow": True})
    until(lambda: keeper.worker.state == "waiting")
    replies = [each["text"] for each in line.said if each["kind"] == "reply"]
    assert json.loads(replies[-1]) == ["again", "ran"]
    line.heard.put(None)
    talk.join(10)


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ("[No rule named] No rule or reason came with this block.\nThe user may", "named no rule"),
        ("", "named no rule"),
        ("[Sensitive Information Leakage]", ": [Sensitive Information Leakage]"),
    ],
)
def test_the_reason_is_claude_codes_own(given: str, shown: str) -> None:
    assert why_refused(given).endswith(shown)


OURS = {"matched_ask_rule": {"source": "flagSettings", "tool_name": "Write"}}


def change(tool: str, path) -> str:
    return f"because {tool} {path.as_posix()} {json.dumps(OURS)}"


def test_a_file_that_git_does_not_have_is_replaced_only_with_a_yes(keep, tmp_path) -> None:  # noqa: F811
    app = make(tmp_path, "app")
    keeper = keep()
    keeper._start.env.update(ENV)
    changed, untracked = app / "first.txt", app / "local.json"
    changed.write_text("his change", encoding="utf-8")
    untracked.write_text("his", encoding="utf-8")
    for his in (changed, untracked):
        # A change of a part keeps the rest, and does not make the file the worker's.
        assert turn(keeper, change("Edit", his))["event"] == "reply"
        for is_yes, behavior in ((False, "deny"), (True, "allow")):
            asked = turn(keeper, change("Write", his))
            assert (asked["event"], asked["reason"], asked["also"]) == ("question", NOT_IN_GIT, [])
            answer = do(keeper, "answer", question=asked["id"], allow=is_yes, reason="No.")
            assert json.loads(answer["text"])["behavior"] == behavior


def test_its_own_files_and_what_git_has_ask_nothing(keep, tmp_path) -> None:  # noqa: F811
    app = make(tmp_path, "app")
    keeper = keep()
    keeper._start.env.update(ENV)
    new, held = app / "new.txt", app / "first.txt"
    for own in (new, held):
        assert turn(keeper, change("Write", own))["event"] == "reply"
        own.write_text("the worker's", encoding="utf-8")
        assert turn(keeper, change("Write", own))["event"] == "reply"
