"""`einherjar connector` as its own process, held to the agreement with Joro's voice.

``agent-connector.yaml`` is a copy. The original belongs to the project that holds both sides;
JORO_CONNECTOR_CONTRACT names it, and then the two are compared.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator
from test_refs import A, B, opened
from test_worker_commands import Shell, shell, working  # noqa: F401 - `shell` is a fixture

from einherjar_cli.cli import _main, build_parser
from einherjar_cli.install import voice
from einherjar_cli.keeper import link, records

FILE = Path(__file__).with_name("agent-connector.yaml")
CONTRACT = yaml.safe_load(FILE.read_text(encoding="utf-8"))
QUESTION = {"id": "3f9c21", "text": "Bash: git push\n  origin", "reason": "", "more": 0}


def check(message: dict, form: str | None = None) -> dict:
    """Fails when a message is not as agreed."""
    schema = {"$ref": f"#/$defs/{form or message['kind']}", "$defs": CONTRACT["$defs"]}
    Draft202012Validator(schema).validate(message)
    return message


def test_the_copy_of_the_agreement_is_the_original() -> None:
    original = os.environ.get("JORO_CONNECTOR_CONTRACT")
    if not original:
        pytest.skip("JORO_CONNECTOR_CONTRACT names the original")
    assert yaml.safe_load(Path(original).read_text(encoding="utf-8")) == CONTRACT


def test_the_examples_fit_the_agreement() -> None:
    examples = CONTRACT["examples"]
    for line in examples["to_connector"] + examples["from_connector"]:
        check(json.loads(line))
    with pytest.raises(Exception, match="is not one of"):
        check({"kind": "here", "agents": [{"id": "a", "platform": "claude", "state": "asleep"}]})


class Running:
    """The connector, started as voice starts it. Every wait has an end."""

    def __init__(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "einherjar_cli", "connector"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:
            self._lines.put(line)

    def tell(self, message: dict | bytes) -> None:
        line = message if isinstance(message, bytes) else json.dumps(message).encode()
        self.process.stdin.write(line + b"\n")
        self.process.stdin.flush()

    def next(self, seconds: float = 10) -> dict:
        line = self._lines.get(timeout=seconds)
        assert line.endswith(b"\n") and not line.endswith(b"\r\n")
        return check(json.loads(line))

    def next_of(self, kind: str) -> dict:
        while (message := self.next())["kind"] != kind:
            pass
        return message

    def until(self, kind: str, **fields) -> dict:
        """The next message of this kind with these fields. What comes before it is let go."""
        while True:
            message = self.next()
            if message["kind"] == kind and all(message.get(k) == v for k, v in fields.items()):
                return message

    def is_quiet(self, seconds: float = 1.2) -> bool:
        try:
            pytest.fail(f"unexpected: {self._lines.get(timeout=seconds)}")
        except queue.Empty:
            return True


@pytest.fixture
def connector():
    started = Running()
    yield started
    started.process.kill()
    started.process.wait(10)


def hello(connector: Running, **more) -> dict:
    connector.tell(check({"kind": "hello", "protocol": 1, **more}))
    ready = connector.next()
    assert ready == {
        "kind": "ready",
        "protocol": 1,
        "can": ["stop", "questions", "talk", "note", "page", "said"],
        "replaces": ["workers"],
    }
    return connector.next()


def test_it_says_nothing_before_hello_and_then_what_is_there(connector: Running) -> None:
    opened(A, agent="unreal", task="build\n the arena", state="working", opened=1.0)
    opened(B, state="waiting", opened=2.0)
    assert connector.is_quiet(1)
    here = hello(connector)
    assert here["agents"] == [
        {
            "id": A,
            "name": "unreal",
            "platform": "claude",
            "task": "build the arena",
            "state": "working",
        },
        {"id": B, "platform": "claude", "task": Path(".").name, "state": "waiting"},
    ]
    assert connector.is_quiet()


def test_nobody_there_is_said_too_and_each_change_within_a_second(connector: Running) -> None:
    assert hello(connector) == {"kind": "here", "agents": []}
    worker = opened(A, state="waiting")
    assert [agent["id"] for agent in connector.next(1)["agents"]] == [A]
    records.write_open(replace(worker, state="working"))
    assert connector.next(1)["agents"][0]["state"] == "working"
    # What voice does not show is no change.
    records.write_open(replace(worker, state="working", last_sign=time.time()))
    assert connector.is_quiet()
    records.remove_open(worker.keeper)
    assert connector.next(1) == {"kind": "here", "agents": []}


def test_only_a_question_that_was_brought_to_the_user_is_sent(connector: Running) -> None:
    worker = opened(A, state="asking", question=QUESTION)
    assert hello(connector)["agents"][0]["state"] == "asking"
    assert connector.is_quiet()
    records.write_open(replace(worker, with_user=True))
    # No keeper answers here, as with an older one, so that is not known to be all of it.
    asked = {"id": "3f9c21", "text": QUESTION["text"], "reason": "", "whole": False, "for": "show"}
    assert connector.next(1) == {"kind": "question", "agent": A, "question": asked}
    # The next one of the same worker has not been brought to the user.
    second = {**QUESTION, "id": "77aa00"}
    records.write_open(replace(worker, question=second))
    assert connector.next(1) == {"kind": "question", "agent": A, "question": None}
    records.write_open(replace(worker, question=second, with_user=True))
    assert connector.next(1)["question"]["id"] == "77aa00"
    records.write_open(replace(worker, state="working", question=None))
    assert connector.next(1)["agents"][0]["state"] == "working"
    assert connector.next(1) == {"kind": "question", "agent": A, "question": None}


def test_a_question_that_is_open_already_comes_right_after_who_is_there(connector: Running) -> None:
    opened(A, state="asking", question=QUESTION, with_user=True)
    hello(connector)
    assert connector.next(1)["question"]["id"] == "3f9c21"


async def test_a_real_question_is_seen_once_it_is_brought_to_the_user(
    shell: Shell,  # noqa: F811
    connector: Running,
) -> None:
    ref = await shell.spawn("ask")
    hello(connector)
    assert connector.is_quiet()
    asked = records.find_open(ref).question["id"]
    await shell.do("ask-user", ref, asked)
    seen = await asyncio.to_thread(connector.next)
    assert (seen["agent"], seen["question"]["id"]) == (ref, asked)
    assert (seen["question"]["text"], seen["question"]["whole"]) == (
        "Write: /elsewhere/a.txt",
        True,
    )


async def test_stop_everything_interrupts_all_and_leaves_them_open(
    shell: Shell,  # noqa: F811
    connector: Running,
    tmp_path: Path,
) -> None:
    refs = [await shell.spawn("hello") for _ in range(2)]
    jobs = [asyncio.create_task(Shell(tmp_path).ask(refs[0], "long job"))]
    await working(refs[0])
    hello(connector)
    connector.tell(check({"kind": "stop", "id": "7", "scope": "everything"}))
    stopped = await asyncio.to_thread(connector.next_of, "stopped")
    assert stopped == {"kind": "stopped", "id": "7", "ok": True}
    await asyncio.gather(*jobs)
    assert {worker.state for worker in records.open_workers()} == {"waiting"}
    assert len(records.open_workers()) == 2


def test_stop_with_nobody_there_and_nobody_reachable(connector: Running) -> None:
    hello(connector)
    connector.tell({"kind": "stop", "id": "1", "scope": "everything"})
    assert connector.next() == {"kind": "stopped", "id": "1", "ok": True}
    opened(A, task="Names", state="working")  # Its process lives, and no keeper answers.
    connector.tell({"kind": "stop", "id": "2", "scope": "everything"})
    stopped = connector.next_of("stopped")
    assert (stopped["id"], stopped["ok"], "Names" in stopped["why"]) == ("2", False, True)


@pytest.fixture
def silent():
    """A keeper that takes a request and does not answer, for as long as the test runs."""
    worker, over = opened(A, agent="unreal", task="arena", state="working"), threading.Event()

    def handle(request: dict):
        over.wait(20)
        return {"event": "ended"}, lambda: None

    server = link.Server(worker.keeper, "", handle)
    threading.Thread(target=server.serve, daemon=True).start()
    yield worker
    over.set()
    server.close()


def test_a_worker_that_does_not_react_holds_nothing_up(connector: Running, silent) -> None:
    hello(connector)
    began = time.monotonic()
    connector.tell({"kind": "stop", "id": "7", "scope": "everything"})
    # Other things go on meanwhile.
    opened(B, state="waiting")
    assert len(connector.next(1.5)["agents"]) == 2
    stopped = connector.next_of("stopped")
    assert time.monotonic() - began < 5
    assert (stopped["ok"], "unreal: arena" in stopped["why"]) == (False, True)


def test_it_ends_with_its_input_also_while_it_stops_workers(connector: Running, silent) -> None:
    hello(connector)
    connector.tell({"kind": "stop", "id": "7", "scope": "everything"})
    began = time.monotonic()
    connector.process.stdin.close()
    assert connector.process.wait(10) == 0
    assert time.monotonic() - began < 3


def test_every_message_about_an_agent_that_is_not_there_gets_its_answer(connector) -> None:
    hello(connector)
    for line in CONTRACT["examples"]["to_connector"]:
        message = json.loads(line)
        connector.tell(message)
        refused = dict.fromkeys(("join", "answer", "page", "history"), "refused")
        answers = {**refused, "say": "returned"}
        if message["kind"] in answers or message["kind"] == "stop":
            answer = connector.next()
            assert answer["kind"] == answers.get(message["kind"], "stopped"), message
            assert answer.get("id") == message.get("id")


def test_what_it_does_not_know_is_ignored(connector: Running) -> None:
    connector.tell(b"no json")
    connector.tell(b"[1]")
    hello(connector)
    for message in ({"kind": "dance"}, {}, {"kind": "say"}, {"kind": "join", "who": "x"}):
        connector.tell(message)
    assert connector.is_quiet()
    connector.tell({"kind": "stop", "id": "8", "scope": "everything", "new": 1})
    assert connector.next()["id"] == "8"


# --- the announcement -------------------------------------------------------------------


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where Joro's voice of this test looks for connectors."""
    where = tmp_path / "voice" / "connectors"
    monkeypatch.setenv("JORO_VOICE_CONNECTORS", str(where))
    program = tmp_path / "bin" / "einherjar.exe"
    program.parent.mkdir()
    program.touch()
    monkeypatch.setattr(sys, "argv", [str(program.with_suffix(""))])
    return where


async def do(*line: str) -> int:
    return await _main(build_parser().parse_args(line))


async def test_it_is_announced_and_withdrawn(folder: Path, tmp_path: Path, capsys) -> None:
    folder.parent.mkdir()
    (folder.parent / "manifest.json").touch()
    for _ in range(2):
        assert await do("install", "--harness", "joro-voice") == 0
    given = check(json.loads((folder / "einherjar.json").read_bytes()), "announcement")
    program = tmp_path / "bin" / "einherjar.exe"
    assert given == {"protocol": 1, "name": "einherjar", "command": [str(program), "connector"]}
    assert [path.name for path in folder.iterdir()] == ["einherjar.json"]
    (folder / "other.json").touch()
    for _ in range(2):
        assert await do("uninstall", "--harness", "joro-voice") == 0
    assert [path.name for path in folder.iterdir()] == ["other.json"]


@pytest.mark.parametrize("is_left", [False, True])
async def test_nothing_is_written_without_voice(folder: Path, capsys, is_left: bool) -> None:
    if is_left:  # Its uninstaller leaves the folder with the user's own files.
        folder.mkdir(parents=True)
    assert await do("install", "--harness", "joro-voice") == 0
    assert "not installed" in capsys.readouterr().out
    assert not folder.exists() or not list(folder.iterdir())


async def test_without_the_program_nothing_is_announced(folder: Path, monkeypatch) -> None:
    folder.mkdir(parents=True)
    (folder.parent / "manifest.json").touch()
    monkeypatch.setattr(sys, "argv", ["pytest"])
    monkeypatch.setattr(voice.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="not found"):
        voice.announce()
    assert not list(folder.iterdir())


async def test_the_one_who_gave_all_the_tasks_is_told_and_nobody_when_there_were_two(
    connector: Running,
    shell: Shell,  # noqa: F811 - a fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def told(here: dict) -> str | None:
        return here["agents"][0].get("caller")

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")
    ref = await shell.spawn("one")
    await shell.ask(ref, "two")
    assert told(hello(connector)) == "session-one"
    assert records.read_known(ref).caller == "session-one"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-two")
    await shell.ask(ref, "three")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-one")
    await shell.ask(ref, "four")
    assert records.find_open(ref).caller == records.read_known(ref).caller == ""
    while told(await asyncio.to_thread(connector.next_of, "here")) is not None:
        pass
