"""The states of an open worker, its files and its connection, with a stand-in for Claude."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from test_open_claude import FAKE, REF, _is_running

from einherjar_cli.keeper import launch, link, records
from einherjar_cli.keeper.records import OpenWorker
from einherjar_cli.keeper.service import CLOSE_AFTER, SAVE_AFTER, WRAP_PROMPT, Keeper, Start

EPISODE = "mcp__munnin__prepend_episode_entry"


class Clock:
    def __init__(self) -> None:
        self.time = 1_000_000.0

    def __call__(self) -> float:
        return self.time


def start_of(folder, kind: str = "ask", **more) -> Start:
    argv = [sys.executable, str(FAKE), "--session-id", REF]
    return Start(
        argv=argv, folder=str(folder), env=dict(os.environ), session_ref=REF, kind=kind, **more
    )


@pytest.fixture
def keep(tmp_path):
    kept = []

    def make(kind: str = "ask", **options) -> Keeper:
        pid = os.getpid()
        worker = OpenWorker(
            keeper="k1",
            pid=pid,
            birth=records.process_birth(pid),
            key="secret",
            session_ref=REF,
            folder=str(tmp_path),
            kind=kind,
        )
        keeper = Keeper(worker, start_of(tmp_path, kind), **options)
        kept.append(keeper)
        return keeper

    yield make
    for keeper in kept:
        keeper._claude.kill()


def do(keeper: Keeper, what: str, **request) -> dict:
    return keeper.handle({"do": what, **request})[0]


def turn(keeper: Keeper, prompt: str, **request) -> dict:
    return do(keeper, "turn", prompt=prompt, **request)


def until(condition, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.01)


class Later:
    """A request that somebody waits for on another thread."""

    def __init__(self, keeper: Keeper, what: str, **request) -> None:
        self._thread = threading.Thread(target=self._run, args=(keeper, what, request))
        self._thread.start()

    def _run(self, keeper, what, request) -> None:
        self.answer = do(keeper, what, **request)

    def result(self) -> dict:
        self._thread.join(15)
        assert not self._thread.is_alive(), "it is still waiting"
        return self.answer


def test_a_reply_and_what_the_files_say(keep) -> None:
    clock = Clock()
    keeper = keep(now=clock)
    clock.time += 5
    answer = turn(keeper, "hello", task="greeting")
    assert answer == {"event": "reply", "text": "HELLO", "is_error": False, "session_ref": REF}
    worker = records.find_open(REF.upper())
    assert (worker.state, worker.task, worker.last_work) == ("waiting", "greeting", clock.time)
    assert (worker.unsaved, worker.has_extra) == (True, False)
    assert records.read_known(REF).unsaved


PICTURE = [{"id": "1", "name": "Read", "input": {"file_path": "/shots/first.png"}}]


def test_the_file_says_since_when_a_worker_is_silent_and_what_still_runs(keep) -> None:
    clock = Clock()
    keeper = keep(now=clock)
    started = clock.time
    job = Later(keeper, "turn", prompt=f"hang {json.dumps(PICTURE)}")
    until(lambda: keeper.worker.unfinished)
    time.sleep(0.2)
    clock.time += 54 * 60
    keeper.tick()
    worker = records.find_open(REF)
    assert (worker.state, worker.last_sign) == ("working", started)
    assert worker.unfinished == ["Read first.png"]
    do(keeper, "stop")
    job.result()
    assert records.find_open(REF).unfinished == []


def test_the_clock_writes_only_what_is_new(keep, monkeypatch) -> None:
    keeper = keep()
    turn(keeper, "hello")
    written = []
    monkeypatch.setattr(records, "write_open", written.append)
    keeper.tick()
    assert written == []
    keeper.heard(("Read a.txt",))
    keeper.tick()
    keeper.tick()
    assert [worker.unfinished for worker in written] == [("Read a.txt",)]


def test_waiting_for_an_answer_is_not_silence(keep) -> None:
    clock = Clock()
    keeper = keep(now=clock)
    asked = turn(keeper, "ask")
    question = keeper._shown
    clock.time += 3600
    allow, keeper._claude.allow = keeper._claude.allow, lambda question: None
    job = Later(keeper, "answer", question=asked["id"], allow=True)
    # The file follows a moment after the keeper's own state.
    until(lambda: getattr(records.find_open(REF), "state", None) == "working")
    assert records.find_open(REF).last_sign == clock.time
    allow(question)
    assert job.result()["event"] == "reply"


def test_a_second_job_is_refused_while_it_works(keep) -> None:
    keeper = keep()
    first = Later(keeper, "turn", prompt="long job", task="login fix")
    until(lambda: keeper.worker.state == "working")
    refused = turn(keeper, "hello")
    assert (refused["event"], refused["text"]) == ("busy", "this worker is working: login fix")
    assert do(keeper, "close")["event"] == "busy"
    assert do(keeper, "stop")["event"] == "interrupted"
    assert first.result()["event"] == "interrupted"


def test_a_new_instruction_takes_the_place_of_the_old_one(keep) -> None:
    keeper = keep()
    first = Later(keeper, "turn", prompt="long job")
    until(lambda: keeper.worker.state == "working")
    answer = turn(keeper, "heard", interrupt=True)
    assert json.loads(answer["text"]) == ["long job", "heard"]
    assert first.result()["event"] == "interrupted"


def test_a_question_ends_the_wait_and_its_answer_goes_on(keep) -> None:
    keeper = keep()
    asked = turn(keeper, "ask")
    assert (asked["event"], asked["folders"]) == ("question", ["/elsewhere"])
    worker = records.find_open(REF)
    assert worker.state == "asking"
    assert worker.question["text"] == "Write: /elsewhere/a.txt"
    assert do(keeper, "wait")["event"] == "question"
    assert do(keeper, "with_user", question=asked["id"])["event"] == "done"
    assert records.find_open(REF).with_user
    answer = do(keeper, "answer", question=asked["id"], allow=True)
    assert json.loads(answer["text"])["behavior"] == "allow"
    worker = records.find_open(REF)
    assert (worker.state, worker.question, worker.with_user) == ("waiting", None, False)
    assert worker.has_extra


def test_a_no_gives_nothing_extra(keep) -> None:
    keeper = keep()
    asked = turn(keeper, "ask")["id"]
    answer = do(keeper, "answer", question=asked, allow=False, reason="not there")
    assert json.loads(answer["text"])["message"] == "not there"
    assert not keeper.worker.has_extra
    assert do(keeper, "answer", question=asked, allow=True)["event"] == "refused"


OURS = {"source": "flagSettings", "tool_name": "Write"}
OF_PROJECT = {"decision_reason_type": "rule", "decision_reason_rule_source": "projectSettings"}


@pytest.mark.parametrize(
    "tool,why,passes",
    [
        ("Write", {"matched_ask_rule": OURS}, True),
        ("Read", {**OF_PROJECT, "decision_reason_rule_source": "flagSettings"}, True),
        ("Write", {"decision_reason_type": "workingDir", "matched_ask_rule": OURS}, False),
        ("Write", {"decision_reason_type": "safetyCheck", "matched_ask_rule": OURS}, False),
        ("Write", OF_PROJECT, False),
        ("Write", {"matched_ask_rule": {"source": "userSettings"}}, False),
        ("Write", {"description": "no cause given"}, False),
        ("Bash", {"matched_ask_rule": OURS}, False),
    ],
)
def test_only_files_within_the_limits_pass_by_themselves(keep, tool, why, passes) -> None:
    keeper = keep()
    answer = turn(keeper, f"because {tool} /x/a.txt {json.dumps(why)}")
    assert answer["event"] == ("reply" if passes else "question")
    if passes:
        assert json.loads(answer["text"])["behavior"] == "allow"
        assert not keeper.worker.has_extra


def test_the_folder_to_allow_is_the_repository_of_the_file(keep, tmp_path) -> None:
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    (tmp_path / "repo" / "src").mkdir()
    (tmp_path / "plain").mkdir()
    keeper = keep()
    why = json.dumps({"decision_reason_type": "workingDir"})
    for path, folder in (("repo/src/a.txt", "repo"), ("plain/a.txt", "plain")):
        asked = turn(keeper, f"because Write {(tmp_path / path).as_posix()} {why}")
        assert [Path(each) for each in asked["folders"]] == [tmp_path / folder]
        decision = json.loads(do(keeper, "answer", question=asked["id"], allow=True)["text"])
        (rule,) = decision["updatedPermissions"]
        assert (rule["type"], rule["destination"]) == ("addDirectories", "session")


def test_a_question_can_be_interrupted(keep) -> None:
    keeper = keep()
    turn(keeper, "ask")
    assert do(keeper, "stop")["event"] == "interrupted"
    assert turn(keeper, "hello")["text"] == "HELLO"


def test_what_claude_says_unasked_is_kept_for_the_next_caller(keep) -> None:
    keeper = keep()
    assert turn(keeper, "later")["text"] == "first"
    until(lambda: keeper._undelivered is not None)
    assert do(keeper, "wait")["text"] == "second"
    assert do(keeper, "wait")["event"] == "idle"
    turn(keeper, "later")
    until(lambda: keeper._undelivered is not None)
    assert turn(keeper, "hello")["earlier"] == "second"


def test_a_new_session_forgets_and_has_a_new_reference(keep) -> None:
    keeper = keep("shared")
    turn(keeper, "remember")
    fresh = do(keeper, "new_session")["session_ref"]
    answer = turn(keeper, "heard", task="second")
    assert answer["session_ref"] == fresh
    assert json.loads(answer["text"]) == ["heard"]
    assert answer["session_ref"] != REF
    assert records.find_open(REF) is None
    assert records.find_open(answer["session_ref"]).task == "second"
    assert records.read_known(REF).kind == "shared"


def test_when_claude_dies_the_caller_is_told_and_the_file_goes(keep) -> None:
    keeper = keep()
    answer = turn(keeper, "die")
    assert answer["event"] == "ended"
    assert "the fake died" in answer["text"]
    assert keeper.finished.is_set()
    assert records.open_workers() == []
    assert records.read_known(REF) is not None
    assert turn(keeper, "hello")["event"] == "ended"


def test_a_forced_end_reaches_whoever_waits(keep) -> None:
    keeper = keep()
    first = Later(keeper, "turn", prompt="long job")
    until(lambda: keeper.worker.state == "working")
    assert do(keeper, "kill")["event"] == "closed"
    assert first.result()["text"] == "this worker was stopped by the user"
    assert records.open_workers() == []


class Saving:
    """The stand-in, whose wrap-up does what the test says."""

    def __init__(self, wrap: str) -> None:
        self.wrap = wrap

    def __call__(self, *args, **options):
        from einherjar_cli.keeper.claude import OpenClaude

        claude = OpenClaude(*args, **options)
        send = claude.send
        self.sent = []

        def changed(text: str) -> None:
            self.sent.append(text)
            send(self.wrap if text == WRAP_PROMPT else text)

        claude.send = changed
        return claude


def test_closing_saves_first_and_only_once(keep) -> None:
    claude = Saving(f"use {EPISODE}")
    keeper = keep(open_claude=claude)
    turn(keeper, "hello")
    assert do(keeper, "save")["event"] == "saved"
    assert not records.read_known(REF).unsaved
    assert do(keeper, "close") == {"event": "closed", "unsaved": False, "session_ref": REF}
    assert claude.sent.count(WRAP_PROMPT) == 1
    assert records.open_workers() == []


@pytest.mark.parametrize("wrap", ["use Read", f"use !{EPISODE}", "fail"])
def test_a_wrap_up_that_saved_nothing_leaves_the_worker_open(keep, wrap) -> None:
    keeper = keep(open_claude=Saving(wrap))
    turn(keeper, "hello")
    assert do(keeper, "close")["event"] == "not_saved"
    assert records.find_open(REF).unsaved
    assert do(keeper, "close", save=False)["unsaved"]


@pytest.mark.parametrize("kind", ["spawn", "shared"])
def test_other_workers_never_save(keep, kind) -> None:
    claude = Saving(f"use {EPISODE}")
    keeper = keep(kind, open_claude=claude)
    turn(keeper, "hello")
    assert do(keeper, "close")["event"] == "closed"
    assert WRAP_PROMPT not in claude.sent
    assert not records.read_known(REF).unsaved


def test_it_saves_and_closes_by_itself_before_the_hour(keep) -> None:
    clock, claude = Clock(), Saving(f"use {EPISODE}")
    keeper = keep(now=clock, open_claude=claude)
    turn(keeper, "hello")
    clock.time += SAVE_AFTER - 1
    keeper.tick()
    assert claude.sent == ["hello"]
    clock.time += 1
    keeper.tick()
    assert keeper.finished.wait(10)
    assert not records.read_known(REF).unsaved


def test_a_failed_save_waits_for_the_hour_and_is_marked(keep) -> None:
    clock, claude = Clock(), Saving("fail")
    keeper = keep(now=clock, open_claude=claude)
    turn(keeper, "hello")
    clock.time += SAVE_AFTER
    keeper.tick()
    until(lambda: len(keeper._outcomes) == 2)
    keeper.tick()
    assert not keeper.finished.is_set()
    clock.time += CLOSE_AFTER - SAVE_AFTER
    keeper.tick()
    assert keeper.finished.is_set()
    assert claude.sent.count(WRAP_PROMPT) == 1
    assert records.read_known(REF).unsaved


def test_after_a_sleep_past_the_hour_it_only_closes(keep) -> None:
    clock, claude = Clock(), Saving(f"use {EPISODE}")
    keeper = keep(now=clock, open_claude=claude)
    turn(keeper, "hello")
    clock.time += CLOSE_AFTER * 5
    keeper.tick()
    assert keeper.finished.is_set()
    assert WRAP_PROMPT not in claude.sent
    assert records.read_known(REF).unsaved


def test_a_worker_with_a_question_is_never_closed_by_time(keep) -> None:
    clock = Clock()
    keeper = keep(now=clock)
    turn(keeper, "ask")
    clock.time += CLOSE_AFTER * 5
    keeper.tick()
    assert records.find_open(REF).state == "asking"


def test_nobody_answers_a_question_of_the_wrap_up_by_itself(keep) -> None:
    clock = Clock()
    keeper = keep(now=clock, open_claude=Saving("ask"))
    turn(keeper, "hello")
    clock.time += SAVE_AFTER
    keeper.tick()
    until(lambda: len(keeper._outcomes) == 2)
    assert "Nobody is here" in keeper._outcomes[-1]["text"]


def test_the_file_of_a_dead_keeper_is_removed(keep) -> None:
    keeper = keep()
    records.write_open(replace(keeper.worker, keeper="k2", birth=1))
    assert [worker.keeper for worker in records.open_workers()] == ["k1"]
    assert not (records.open_dir() / "k2.json").exists()


# --- the connection ---------------------------------------------------------------------------


@pytest.fixture
def server():
    records.open_dir().mkdir(parents=True)
    lost = []
    server = link.Server(
        "t" + str(os.getpid()),
        "right",
        lambda request: (
            time.sleep(request.get("wait", 0)) or {"got": request},
            lambda: lost.append(request),
        ),
    )
    threading.Thread(target=server.serve, daemon=True).start()
    yield server, lost
    server.close()


def test_a_request_gets_its_answer(server) -> None:
    keeper = "t" + str(os.getpid())
    assert link.call(keeper, "right", {"text": "→ é"}) == {"got": {"text": "→ é"}}


def test_a_wrong_key_is_turned_away_and_harms_nobody(server) -> None:
    keeper = "t" + str(os.getpid())
    with pytest.raises(link.NotReachable):
        link.call(keeper, "wrong", {})
    assert link.call(keeper, "right", {}) == {"got": {}}


def test_an_answer_that_nobody_took_is_noticed(server) -> None:
    from multiprocessing.connection import Client

    _, lost = server
    connection = Client(link.address_of("t" + str(os.getpid())), authkey=b"right")
    connection.send_bytes(b'{"wait": 0.3}')
    connection.close()
    until(lambda: lost)


def test_nobody_there(server) -> None:
    with pytest.raises(link.NotReachable):
        link.call("nobody", "right", {})


# --- the program ------------------------------------------------------------------------------


def test_a_keeper_opens_works_and_leaves(tmp_path) -> None:
    os.environ.pop("KEEPER_TEST", None)
    start = replace(start_of(tmp_path), env={**launch.worker_env("ask"), "KEEPER_TEST": "yes"})
    keeper, key = launch.open_worker(start)
    worker = records.find_open(REF)
    try:
        assert not launch.key_file(keeper).exists()
        for prompt, expected in (
            ("env KEEPER_TEST", "yes"),
            ("env EINHERJAR_WORKER", "ask"),
            ("env CLAUDECODE", "(not set)"),
            ("where", str(tmp_path)),
        ):
            answer = link.call(keeper, key, {"do": "turn", "prompt": prompt})
            assert answer["text"].lower() == expected.lower()
    finally:
        assert link.call(keeper, key, {"do": "close", "save": False})["event"] == "closed"
    until(lambda: not _is_running(worker.pid))
    assert [path.name for path in records.open_dir().glob("*")] == ["opening.lock"]


def test_one_session_is_never_open_twice(tmp_path) -> None:
    results = []

    def open_one() -> None:
        try:
            results.append(launch.open_worker(start_of(tmp_path)))
        except launch.KeeperError as exc:
            results.append(str(exc))

    threads = [threading.Thread(target=open_one) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(launch.OPEN_ALREADY) == 2
    assert len(records.open_workers()) == 1


def test_a_claude_that_cannot_start_is_reported(tmp_path) -> None:
    start = replace(start_of(tmp_path), argv=[str(tmp_path / "missing.exe")])
    with pytest.raises(launch.KeeperError, match="Claude could not start"):
        launch.open_worker(start)
    assert records.open_workers() == []
