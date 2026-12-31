"""One open Claude, against a stand-in that speaks its protocol."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from einherjar_cli.keeper import gate
from einherjar_cli.keeper.claude import ClaudeClosed, OpenClaude, _short_name
from einherjar_cli.keeper.records import process_birth

FAKE = Path(__file__).with_name("fake_claude.py")
REF = "3f8a2b1c-9d4e-4f7a-8e2b-5c6d9a1b4e7f"


class Heard:
    def __init__(self) -> None:
        self.events: queue.Queue = queue.Queue()
        self.unfinished: list[tuple[str, ...]] = []
        self.words: list[str] = []
        self.work: list[tuple] = []

    def heard(self, unfinished) -> None:
        self.unfinished.append(unfinished)

    def busy(self) -> None:
        pass

    def taken(self, key) -> None:
        pass

    def said(self, text) -> None:
        self.words.append(text)

    def works(self, now, name=None, count=None) -> None:
        self.work.append((now, name, count))

    def replied(self, reply) -> None:
        self.events.put(reply)

    def asked(self, question) -> None:
        self.events.put(question)

    def withdrawn(self, request_id) -> None:
        self.events.put(("withdrawn", request_id))

    def ended(self, detail) -> None:
        self.events.put(("ended", detail))

    def next(self):
        return self.events.get(timeout=15)


@pytest.fixture
def opened(tmp_path):
    heard = Heard()
    claude = OpenClaude(
        [sys.executable, str(FAKE), "--session-id", REF],
        cwd=str(tmp_path),
        env=os.environ,
        listener=heard,
    )
    yield claude, heard
    claude.kill()


def test_it_stays_open_between_messages(opened) -> None:
    claude, heard = opened
    claude.send("hello → again")
    first = heard.next()
    assert (first.text, first.session_ref, first.is_error) == ("HELLO → AGAIN", REF, False)
    claude.send("heard")
    assert json.loads(heard.next().text) == ["hello → again", "heard"]


def test_an_interrupted_job_takes_a_new_message(opened) -> None:
    claude, heard = opened
    claude.send("long job")
    time.sleep(0.3)
    claude.interrupt()
    assert heard.next().was_interrupted
    claude.send("heard")
    reply = heard.next()
    assert not reply.was_interrupted
    assert json.loads(reply.text)[0] == "long job"


def test_a_failed_turn_is_an_error_but_no_interruption(opened) -> None:
    claude, heard = opened
    claude.send("fail")
    reply = heard.next()
    assert (reply.text, reply.is_error, reply.was_interrupted) == ("it failed", True, False)


def test_a_yes_holds_for_the_session_only(opened) -> None:
    claude, heard = opened
    claude.send("ask")
    question = heard.next()
    assert question.folders == ("/elsewhere",)
    assert question.describe() == "Write: /elsewhere/a.txt"
    claude.allow(question)
    decision = json.loads(heard.next().text)
    assert decision["behavior"] == "allow"
    assert decision["updatedInput"] == {"file_path": "/elsewhere/a.txt"}
    assert [rule["destination"] for rule in decision["updatedPermissions"]] == ["session"]


def test_a_no_carries_its_reason(opened) -> None:
    claude, heard = opened
    claude.send("ask")
    claude.deny(heard.next(), "not that folder")
    assert json.loads(heard.next().text) == {"behavior": "deny", "message": "not that folder"}


def test_a_new_session_in_the_same_claude(opened) -> None:
    claude, heard = opened
    claude.send("remember this")
    heard.next()
    claude.send("/clear")
    cleared = heard.next()
    assert cleared.session_ref != REF
    claude.send("heard")
    reply = heard.next()
    assert reply.session_ref == cleared.session_ref
    assert json.loads(reply.text) == ["heard"]


def test_only_tools_that_succeeded_are_named_and_only_for_their_turn(opened) -> None:
    claude, heard = opened
    claude.send("use Read !Write mcp__munnin__create_episode")
    assert heard.next().done == ("Read", "mcp__munnin__create_episode")
    claude.send("hello")
    assert heard.next().done == ()


def test_a_call_is_unfinished_until_its_result_also_when_it_failed(opened) -> None:
    claude, heard = opened
    claude.send("use Read !Write")
    assert heard.next().done == ("Read",)
    # The first words of the turn, each call and its result, and the end of the turn.
    assert heard.unfinished == [(), ("Read",), (), ("Write",), (), ()]


def test_calls_of_a_subagent_count_and_none_outlives_its_turn(opened) -> None:
    claude, heard = opened
    calls = [
        {"id": "1", "name": "Agent", "input": {"prompt": "look for the secret"}},
        {"id": "2", "name": "Bash", "input": {"command": "pytest -q"}, "of": "1"},
    ]
    claude.send(f"hang {json.dumps(calls)}")
    deadline = time.monotonic() + 10
    while ("Agent", "Bash pytest -q") not in heard.unfinished:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    claude.interrupt()
    assert heard.next().was_interrupted
    assert heard.unfinished[-1] == ()


@pytest.mark.parametrize(
    ("tool", "given", "name"),
    [
        ("Read", {"file_path": r"C:\work\shots\first.png"}, "Read first.png"),
        ("Edit", {"file_path": "/work/a.py", "old_string": "x", "new_string": "y"}, "Edit a.py"),
        ("Grep", {"pattern": "password", "path": "/work/src/"}, "Grep src"),
        ("Grep", {"pattern": "password"}, "Grep"),
        ("Glob", {"path": "/"}, "Glob /"),
        ("Bash", {"command": "cd /work\n  uv run pytest"}, "Bash cd /work uv run pytest"),
        ("Bash", {"command": "x" * 41}, f"Bash {'x' * 39}…"),
        ("mcp__mail__send", {"body": "Dear Sir"}, "mcp__mail__send"),
    ],
)
def test_a_call_is_named_in_short(tool: str, given: dict, name: str) -> None:
    assert _short_name(tool, given) == name


def test_an_end_by_itself_says_why_and_takes_no_more_messages(opened) -> None:
    claude, heard = opened
    claude.send("die")
    assert heard.next() == ("ended", "the fake died")
    with pytest.raises(ClaudeClosed):
        claude.send("hello")


def test_closing_waits_for_a_normal_end(opened) -> None:
    claude, heard = opened
    claude.send("hello")
    heard.next()
    claude.close()
    assert heard.next() == ("ended", "exit code 0")


def _is_running(pid: int) -> bool:
    return process_birth(pid) is not None


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows has job objects")
def test_a_busy_claude_ends_with_the_process_that_holds_it(tmp_path) -> None:
    holder = textwrap.dedent(f"""
        import os, sys, time
        sys.path.insert(0, {str(Path(__file__).parent)!r})
        from test_open_claude import FAKE, REF, Heard
        from einherjar_cli.keeper.claude import OpenClaude
        claude = OpenClaude([sys.executable, str(FAKE), "--session-id", REF],
                            cwd=".", env=os.environ, listener=Heard())
        claude.send("long job")
        print(claude._process.pid, flush=True)
        time.sleep(60)
    """)
    process = subprocess.Popen(
        [sys.executable, "-c", holder], cwd=tmp_path, stdout=subprocess.PIPE, text=True
    )
    pid = int(process.stdout.readline())
    time.sleep(0.5)
    assert _is_running(pid)
    process.kill()
    process.wait()
    deadline = time.monotonic() + 10
    while _is_running(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _is_running(pid)


@pytest.mark.parametrize(
    "request_",
    [
        {"subtype": "hook_callback", "callback_id": gate.BEFORE, "input": {"tool_name": "Read"}},
        {"subtype": "something new"},
    ],
)
def test_its_end_is_told_also_when_it_closes_before_an_answer(tmp_path, request_) -> None:
    message = {"type": "control_request", "request_id": "1", "request": request_}
    program = "import os, sys, time; sys.stdin.readline(); os.close(0); "
    program += f"print({json.dumps(message)!r}, flush=True); time.sleep(0.3)"
    heard = Heard()
    claude = OpenClaude(
        [sys._base_executable, "-c", program],
        cwd=str(tmp_path),
        env=os.environ,
        listener=heard,
        through=gate.Gate(),
    )
    try:
        assert heard.events.get(timeout=5)[0] == "ended"
    finally:
        claude.kill()
