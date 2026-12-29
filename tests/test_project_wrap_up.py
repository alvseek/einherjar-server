"""Closing a worker that has worked in a repository, with real Git and a stand-in for Claude."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from git_repositories import ENV, commit, git, make, on_remote, with_submodule
from test_keeper import EPISODE, Clock, do, turn, until
from test_open_claude import REF

from einherjar_cli.keeper import commands, records
from einherjar_cli.keeper.claude import OpenClaude, Question
from einherjar_cli.keeper.records import OpenWorker
from einherjar_cli.keeper.service import (
    CLOSE_AFTER,
    PROJECT_PROMPT,
    SAVE_AFTER,
    WRAP_PROMPT,
    Keeper,
    Start,
)
from einherjar_cli.tray import workers as tray

DONE = "Context #5\n\nWrap-up complete (memory update: fresh)"


class Wrapping:
    """The stand-in: a wrap-up of either kind does what the test says."""

    def __init__(self, **wrap) -> None:
        self.wrap = {"use": [EPISODE], "say": DONE, **wrap}
        self.sent: list[str] = []

    def __call__(self, *args, **options) -> OpenClaude:
        claude = OpenClaude(*args, **options)
        send = claude.send

        def changed(text: str) -> None:
            is_wrap = text == WRAP_PROMPT or text.startswith(PROJECT_PROMPT)
            self.sent.append(text)
            send(f"wrap {json.dumps(self.wrap)}" if is_wrap else text)

        claude.send = changed
        return claude

    @property
    def kinds(self) -> list[str]:
        return [
            "memory" if text == WRAP_PROMPT else "project"
            for text in self.sent
            if text == WRAP_PROMPT or text.startswith(PROJECT_PROMPT)
        ]


@pytest.fixture
def open_in(monkeypatch):
    import sys

    from test_open_claude import FAKE

    kept = []

    def make_keeper(folder: Path, claude: Wrapping, kind: str = "ask", now=None, **start) -> Keeper:
        pid = os.getpid()
        birth = records.process_birth(pid)
        worker = OpenWorker("k1", pid, birth, "secret", REF, str(folder), kind)
        argv = [sys.executable, str(FAKE), "--session-id", REF]
        begin = Start(argv, str(folder), ENV, REF, kind, **start)
        clock = {"now": now} if now else {}
        keeper = Keeper(worker, begin, open_claude=claude, **clock)
        kept.append(keeper)
        return keeper

    yield make_keeper
    for keeper in kept:
        keeper._claude.kill()


def push(folder: Path, arguments: str = "push origin main") -> str:
    return f'git -C "{folder.as_posix()}" {arguments}'


def refuse_pushes(base: Path, name: str) -> None:
    hook = base / f"{name}.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)


def test_closing_pushes_its_own_work_without_a_question(tmp_path, open_in) -> None:
    app = make(tmp_path, "app")
    claude = Wrapping(run=[push(app)])
    keeper = open_in(app, claude)
    turn(keeper, "hello")
    made = commit(app, "work.txt")
    (app / "of-the-user.txt").write_text("x", encoding="utf-8")
    answer = do(keeper, "close")
    assert (answer["event"], answer["unsaved"], answer["report"]) == ("closed", False, DONE)
    assert answer["left"] == "app: 1 changed file"
    assert on_remote(tmp_path, "app") == made
    assert claude.kinds == ["project"]
    assert claude.sent[-1].endswith(f"- {app.as_posix()}\n")
    known = records.read_known(REF)
    assert (known.unwrapped, known.unsaved, known.left) == (False, False, "app: 1 changed file")


def test_the_same_push_is_a_question_before_and_after_the_wrap_up(tmp_path, open_in) -> None:
    app = make(tmp_path, "app")
    keeper = open_in(app, Wrapping())
    asked = turn(keeper, "wrap " + json.dumps({"run": [push(app)], "say": "x"}))
    assert (asked["event"], asked["text"]) == ("question", f"Bash: {push(app)}")
    do(keeper, "answer", question=asked["id"], allow=False)
    assert do(keeper, "save")["event"] == "saved"
    assert turn(keeper, "wrap " + json.dumps({"run": [push(app)], "say": "x"}))["event"] == (
        "question"
    )


@pytest.mark.parametrize("what", ["push --force origin main", "push origin main:release"])
def test_other_pushes_still_ask_and_closing_again_goes_on(tmp_path, open_in, what) -> None:
    app = make(tmp_path, "app")
    claude = Wrapping(run=[push(app, what)])
    keeper = open_in(app, claude)
    turn(keeper, "hello")
    asked = do(keeper, "close")
    assert (asked["event"], asked["text"]) == ("question", f"Bash: {push(app, what)}")
    assert do(keeper, "close")["event"] == "busy"
    # Its own push passes beside the open question, and changes nothing about it.
    passed = []
    allow = keeper._claude.allow
    keeper._claude.allow = passed.append
    keeper.asked(Question("own", "Bash", {"command": push(app)}, ""))
    keeper._claude.allow = allow
    assert [each.request_id for each in passed] == ["own"]
    assert (keeper.worker.question["id"], keeper.worker.question["more"]) == (asked["id"], 0)
    assert do(keeper, "answer", question=asked["id"], allow=False)["event"] == "reply"
    assert do(keeper, "close")["event"] == "closed"
    assert claude.kinds == ["project"]  # Not a second time.


def test_a_deploy_asks_during_the_wrap_up_too(tmp_path, open_in) -> None:
    app = make(tmp_path, "app")
    keeper = open_in(app, Wrapping(run=["kamal deploy"]))
    turn(keeper, "hello")
    assert do(keeper, "close")["event"] == "question"


def test_a_push_that_fails_leaves_it_open_whatever_it_says(tmp_path, open_in) -> None:
    app = make(tmp_path, "app")
    refuse_pushes(tmp_path, "app")
    claude = Wrapping(run=[push(app)])
    keeper = open_in(app, claude)
    turn(keeper, "hello")
    commit(app, "work.txt")
    answer = do(keeper, "close")
    assert (answer["event"], answer["text"].splitlines()[0]) == (
        "not_pushed",
        "app: 1 commit not pushed",
    )
    assert records.find_open(REF).unwrapped
    (tmp_path / "app.git" / "hooks" / "pre-receive").unlink()
    assert do(keeper, "close")["event"] == "closed"
    assert claude.kinds == ["project", "project"]


@pytest.mark.parametrize("say", ["WRAP-UP INCOMPLETE: a.txt", "done", ""])
def test_only_a_report_of_completion_closes_it(tmp_path, open_in, say) -> None:
    app = make(tmp_path, "app")
    keeper = open_in(app, Wrapping(say=say))
    turn(keeper, "hello")
    answer = do(keeper, "close")
    assert answer["event"] == "not_pushed"
    assert "does not report" in answer["text"]
    assert do(keeper, "close", save=False)["event"] == "closed"


def test_memory_that_was_not_saved_leaves_it_open(tmp_path, open_in) -> None:
    app = make(tmp_path, "app")
    keeper = open_in(app, Wrapping(use=["Read"]))
    turn(keeper, "hello")
    assert do(keeper, "close")["event"] == "not_saved"


def test_a_nested_repository_counts_too(tmp_path, open_in) -> None:
    outer, inner = with_submodule(tmp_path)
    claude = Wrapping(run=[push(outer)])
    keeper = open_in(outer, claude)
    turn(keeper, "hello")
    made = commit(inner, "work.txt")
    git(outer, "commit", "-q", "-am", "pointer")
    answer = do(keeper, "close")
    assert answer["text"].splitlines()[0] == "parts/inner: 1 commit not pushed"
    claude.wrap["run"] = [push(inner), push(outer)]
    assert do(keeper, "close")["event"] == "closed"
    assert on_remote(tmp_path, "inner") == made
    assert on_remote(tmp_path, "outer") == git(outer, "rev-parse", "HEAD")


def test_outside_a_repository_it_saves_memory_only(tmp_path, open_in) -> None:
    claude = Wrapping()
    keeper = open_in(tmp_path, claude)
    turn(keeper, "hello")
    assert do(keeper, "close") == {
        "event": "closed",
        "unsaved": False,
        "report": DONE,
        "session_ref": REF,
    }
    assert claude.kinds == ["memory"]


def test_a_worker_with_a_definition_saves_memory_only(tmp_path, open_in) -> None:
    app = make(tmp_path, "app")
    claude = Wrapping()
    keeper = open_in(app, claude, is_limited=True)
    turn(keeper, "hello")
    assert do(keeper, "close")["event"] == "closed"
    assert claude.kinds == ["memory"]


@pytest.mark.parametrize("kind", ["spawn", "shared"])
def test_workers_without_a_memory_only_close(tmp_path, open_in, kind) -> None:
    app = make(tmp_path, "app")
    claude = Wrapping(run=[push(app)])
    keeper = open_in(app, claude, kind)
    turn(keeper, "hello")
    commit(app, "work.txt")
    answer = do(keeper, "close")
    assert answer == {"event": "closed", "unsaved": False, "session_ref": REF}
    assert claude.kinds == []


def test_saving_without_closing_touches_no_repository_and_closing_does(tmp_path, open_in) -> None:
    app = make(tmp_path, "app")
    claude = Wrapping()
    keeper = open_in(app, claude)
    turn(keeper, "hello")
    assert do(keeper, "save")["event"] == "saved"
    worker = records.find_open(REF)
    assert (worker.unsaved, worker.unwrapped) == (False, True)
    claude.wrap["use"] = []  # Nothing new to remember is no failure.
    assert do(keeper, "close")["event"] == "closed"
    assert claude.kinds == ["memory", "project"]


def test_nothing_done_needs_no_wrap_up(tmp_path, open_in) -> None:
    claude = Wrapping()
    keeper = open_in(make(tmp_path, "app"), claude)
    assert do(keeper, "close")["event"] == "closed"
    assert claude.kinds == []


def test_by_itself_it_saves_memory_only_and_says_what_is_left(tmp_path, open_in, capsys) -> None:
    app, clock = make(tmp_path, "app"), Clock()
    claude = Wrapping(run=[push(app)])
    keeper = open_in(app, claude, now=clock)
    turn(keeper, "hello")
    commit(app, "work.txt")
    clock.time += SAVE_AFTER
    keeper.tick()
    assert keeper.finished.wait(20)
    assert claude.kinds == ["memory"]
    known = records.read_known(REF)
    assert (known.unsaved, known.unwrapped) == (False, True)  # The push was refused.
    assert known.left == "app: 1 commit not pushed"
    from einherjar_cli.cli import build_parser

    records.write_known(replace(known, last_work=__import__("time").time()))
    commands.run(build_parser().parse_args(["workers"]))
    assert "left in its folder: app: 1 commit not pushed" in capsys.readouterr().out
    assert commands.run(build_parser().parse_args(["close-worker", REF])) == 0
    assert "closed already\nleft in its folder" in capsys.readouterr().out


def test_past_the_hour_and_when_forced_it_says_what_is_left(tmp_path, open_in) -> None:
    app, clock = make(tmp_path, "app"), Clock()
    (app / "open.txt").write_text("x", encoding="utf-8")
    for end in ("hour", "kill"):
        claude = Wrapping()
        keeper = open_in(app, claude, now=clock)
        turn(keeper, "hello")
        if end == "hour":
            clock.time += CLOSE_AFTER
            keeper.tick()
        else:
            assert do(keeper, "kill")["left"] == "app: 1 changed file"
        assert keeper.finished.is_set()
        assert claude.kinds == []
        assert records.read_known(REF).left == "app: 1 changed file"


def test_a_failed_save_of_the_hour_does_not_silence_a_later_close(tmp_path, open_in) -> None:
    app, clock = make(tmp_path, "app"), Clock()
    claude = Wrapping(use=[])
    keeper = open_in(app, claude, now=clock)
    turn(keeper, "hello")
    clock.time += SAVE_AFTER
    keeper.tick()
    until(lambda: len(keeper._outcomes) == 2)
    claude.wrap["run"] = [push(app, "push --force")]
    assert do(keeper, "close")["event"] == "question"


def test_opened_again_it_still_knows_what_it_owes(tmp_path, open_in) -> None:
    app = make(tmp_path, "app")
    claude = Wrapping()
    keeper = open_in(app, claude, unwrapped=True, opened=1_600_000_000.0)
    commit(app, "work.txt", env={"GIT_COMMITTER_DATE": "2021-01-01T00:00:00Z"})
    assert do(keeper, "close")["text"].startswith("app: 1 commit not pushed")
    assert claude.kinds == ["project"]


def test_the_tray_says_what_was_left_or_not_pushed(monkeypatch) -> None:
    said: list[str] = []
    worker = OpenWorker("k", 1, 1, "", REF, "/app", "ask", task="login fix")
    for answer in (
        {"event": "closed"},
        {"event": "closed", "left": "app: 1 changed file"},
        {"event": "not_pushed", "text": "app: 1 commit not pushed"},
    ):
        monkeypatch.setattr(tray.link, "call", lambda *_, given=answer: given)
        tray.close(worker, said.append)
    assert said == [
        "login fix was closed. Left in its folder: app: 1 changed file",
        "login fix: waiting. It stays open: app: 1 commit not pushed",
    ]
