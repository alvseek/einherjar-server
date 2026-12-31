"""The user talks to a worker: the connector as its own process, real keepers, a made-up Claude."""

# ruff: noqa: F811 - `shell` and `connector` are fixtures

from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path

import pytest
from test_connector import CONTRACT, Running, check, connector, hello  # noqa: F401
from test_keeper import Clock, Later, do, keep, turn, until  # noqa: F401 - keep: a fixture
from test_open_claude import REF
from test_refs import opened
from test_worker_commands import Shell, shell, working  # noqa: F401

from einherjar_cli.keeper import link, records
from einherjar_cli.keeper import talk as talk_module
from einherjar_cli.keeper.claude import Question, Reply
from einherjar_cli.keeper.connector import _MOST
from einherjar_cli.keeper.service import CLOSE_AFTER
from einherjar_cli.keeper.talk import CALLER_SPEAKS, USER_SPEAKS, read_note

MAP = "Use the other map."
DONE = "**Done**. I use the other map."
SCRIPTS = {
    "build": [["say", "The arena is half built."], ["tool", "Bash"], ["hang"]],
    MAP: [["ask", "rm build.log"], ["say", DONE], ["end", DONE]],
    "quick": [["say", "Done."], ["end", "Done."]],
    "push": [["ask", "git push"], ["say", "Pushed."], ["end", "Pushed."]],
}
#: `work` says more than these when the product knows more.
MORE = ("asked", "thinks", "writes", "wants", "tool")


class Talking:
    """The user with one agent."""

    def __init__(self, connector: Running, ref: str) -> None:
        self.connector, self.ref, self._numbers = connector, ref, 0

    def tell(self, kind: str, **more) -> None:
        self.connector.tell(check({"kind": kind, "agent": self.ref, **more}))

    def join(self) -> None:
        self.tell("join")
        self.until("joined")

    def say(self, text: str, when: str = "ask", spoken: bool = False) -> str:
        self._numbers += 1
        self.tell("say", id=str(self._numbers), text=text, spoken=spoken, when=when)
        return str(self._numbers)

    def next(self) -> dict:
        while (message := self.connector.next())["kind"] == "here":
            pass
        assert message.get("agent", self.ref) == self.ref
        return message

    def rest(self, seconds: float = 1) -> list[dict]:
        """What still comes within this time."""
        found = []
        with suppress(queue.Empty):
            while True:
                found.append(self.connector.next(seconds))
        return found

    def until(self, kind: str, **fields) -> dict:
        return self.connector.until(kind, **fields)


@pytest.fixture(autouse=True)
def claude_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where the conversations of this test are."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    (tmp_path / "claude" / "projects" / "p").mkdir(parents=True)
    return tmp_path / "claude" / "projects" / "p"


def write_session(home: Path, ref: str, *said: str) -> None:
    rows = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": t}]}} for t in said
    ]
    (home / f"{ref}.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")


@pytest.fixture
async def agent(shell: Shell, connector: Running) -> Talking:
    """An open agent that knows the scripts."""
    await shell.ask("unreal", "learn", theme="build the arena")
    ref = shell.ref
    await shell.ask(ref, f"learn {json.dumps(SCRIPTS)}", theme="build the arena")
    hello(connector)
    return Talking(connector, ref)


async def off(act, *given, **named):
    """Waiting for the connector must not hold up the commands beside it."""
    return await asyncio.to_thread(act, *given, **named)


def begin(tmp_path: Path, ref: str, prompt: str) -> tuple[Shell, asyncio.Task]:
    """The agent who started it gives it a task, and waits."""
    caller = Shell(tmp_path)
    return caller, asyncio.create_task(caller.ask(ref, prompt, theme="build the arena"))


async def heard(shell: Shell, ref: str) -> list[str]:
    await shell.ask(ref, "heard")
    return json.loads(shell.reply)


async def play(lines: list[str], talk: Talking) -> None:
    """A talk of the agreement, line by line. Ids and seconds are those of today."""
    question = None
    for line in lines:
        side, _, text = line.partition(" ")
        expected = {**json.loads(text), "agent": talk.ref}
        if side == "<":
            if expected["kind"] == "answer":
                expected["question"] = question
            talk.connector.tell(expected)
            continue
        got = await off(talk.next)
        while got["kind"] == "work" and got["now"] in MORE and got["now"] != expected.get("now"):
            got = await off(talk.next)
        if got["kind"] == "question" and got["question"]:
            question = got["question"]["id"]
            expected["question"]["id"] = question
            assert expected["question"].items() <= got["question"].items()
            expected["question"] = got["question"]
        if "seconds" in expected:
            assert got["seconds"] >= 0
            expected["seconds"] = got["seconds"]
        assert expected.items() <= got.items(), line


async def test_the_talk_of_the_agreement_word_for_word(agent: Talking, tmp_path: Path) -> None:
    caller, task = begin(tmp_path, agent.ref, "build")
    await working(agent.ref)
    await asyncio.sleep(0.5)  # It has said its first words, and its tool runs.
    await play(CONTRACT["conversation"], agent)
    await task
    assert "status:     interrupted" in caller.out and "the user interrupted this" in caller.out
    assert await off(agent.connector.next_of, "here")


async def test_who_listens_takes_nothing_from_the_one_who_waits(agent, tmp_path, shell) -> None:
    caller, task = begin(tmp_path, agent.ref, "push")
    await asyncio.wait_for(task, 20)
    assert "Bash: git push" in caller.out
    agent.join()
    asked = await off(agent.until, "question")
    assert (asked["question"]["for"], asked["question"]["text"]) == ("user", "Bash: git push")
    waiting = Shell(tmp_path)
    wait = asyncio.create_task(waiting.do("wait", agent.ref))
    await asyncio.sleep(0.5)
    agent.tell("answer", question=asked["question"]["id"], allow=True)
    await off(agent.until, "reply", text="Pushed.")
    await off(agent.until, "work", now="answer")
    await asyncio.wait_for(wait, 10)
    assert (waiting.code, waiting.reply) == (0, "Pushed.")


async def test_nobody_else_reaches_the_agent_while_the_user_is_there(agent, shell) -> None:
    await shell.ask(agent.ref, "push")
    question = records.find_open(agent.ref).question["id"]
    agent.join()
    await off(agent.until, "question")
    for line in (
        ("allow", agent.ref, question),
        ("deny", agent.ref, question, "no"),
        ("ask-user", agent.ref, question),
        ("close-worker", agent.ref),
    ):
        await shell.do(*line)
        assert (shell.code, "the user is talking to this agent" in shell.err) == (1, True), line
    for options in ({}, {"interrupt": True}, {"folder": str(Path.cwd().parent)}):
        await shell.ask(agent.ref, "quick", **options)
        assert (shell.code, "the user is talking to this agent" in shell.err) == (1, True)
    assert records.find_open(agent.ref).question["id"] == question
    assert "    the user is talking to it\n" in (await shell.do("workers")).out
    agent.tell("leave", note=False)
    await asyncio.sleep(0.5)
    await shell.do("allow", agent.ref, question)
    assert (shell.code, shell.reply) == (0, "Pushed.")
    assert "talking to it" not in (await shell.do("workers")).out


async def test_a_waiting_command_for_what_the_user_began_is_refused(agent, shell) -> None:
    agent.join()
    agent.say("build")
    await off(agent.until, "work", now="tool")
    await shell.do("wait", agent.ref)
    assert (shell.code, "the user is talking" in shell.err) == (1, True)
    await shell.do("stop", agent.ref)
    assert shell.code == 0
    await off(agent.until, "work", now="aborted")


async def test_when_voice_dies_the_question_goes_back_to_who_began_the_turn(
    agent, tmp_path, shell
) -> None:
    agent.join()
    caller = Shell(tmp_path)
    # Not refused: it was there first.
    agent.tell("leave", note=False)
    await asyncio.sleep(0.5)
    await shell.ask(agent.ref, f"learn {json.dumps({'later': [['hang']]})}")
    task = asyncio.create_task(caller.ask(agent.ref, "several /x/1 /x/2", theme="t"))
    await asyncio.wait_for(task, 10)
    first = records.find_open(agent.ref).question["id"]
    agent.join()
    await off(agent.until, "question")
    wait = asyncio.create_task(caller.do("wait", agent.ref))
    await asyncio.sleep(0.5)
    agent.tell("answer", question=first, allow=True)
    second = await off(agent.until, "question")
    assert second["question"]["text"] == "Read: /x/2"
    assert not wait.done()
    agent.connector.process.kill()
    await asyncio.wait_for(wait, 10)
    assert "Read: /x/2" in caller.out and second["question"]["id"] in caller.out
    assert not records.find_open(agent.ref).is_joined
    await shell.do("allow", agent.ref, second["question"]["id"])
    assert json.loads(shell.reply) == {"/x/1": "allow", "/x/2": "allow"}


async def test_a_question_of_the_users_own_turn_stays_the_users_after_leaving(agent, shell) -> None:
    agent.join()
    agent.say("push")
    asked = (await off(agent.until, "question"))["question"]
    agent.tell("leave", note=False)
    shown = (await off(agent.until, "question"))["question"]
    assert (shown["id"], shown["for"], shown["whole"]) == (asked["id"], "show", True)
    await shell.do("allow", agent.ref, asked["id"])
    # The answer to what the user said is not for somebody else.
    assert "status:     answered" in shell.out and "Pushed." not in shell.out
    assert (await off(agent.until, "question"))["question"] is None
    assert "Pushed." not in (await shell.do("wait", agent.ref)).out


async def test_words_that_wait_go_in_together_and_a_command_alone(agent, shell) -> None:
    agent.join()
    agent.say("build", spoken=True)
    await off(agent.until, "work", now="tool")
    one, two = agent.say("one", "after", spoken=True), agent.say("two", "after")
    three, four = agent.say("/cost", "after"), agent.say("four", "after")
    for number in (one, two, three, four):
        await off(agent.until, "waiting", id=number)
    agent.tell("stop", scope="reply", id="s1")
    seen = []
    while not seen or seen[-1] != ("arrived", four):
        message = await off(agent.next)
        if message["kind"] in ("arrived", "stopped"):
            seen.append((message["kind"], message["id"]))
        elif message["kind"] == "work" and message["now"] in ("began", "his", "aborted", "answer"):
            seen.append(message["now"])
    seen.remove(("stopped", "s1"))
    assert seen == [
        *("aborted", ("arrived", one), ("arrived", two), "began", "his", "answer"),
        *(("arrived", three), "began", "his", "answer", ("arrived", four)),
    ]
    await off(agent.until, "work", now="answer")
    agent.tell("leave", note=False)
    await asyncio.sleep(0.5)
    said = await heard(shell, agent.ref)
    first = f"{USER_SPEAKS}\n[spoken] build"
    assert said[-5:] == [first, "[spoken] one\n\ntwo", "/cost", "four", f"{CALLER_SPEAKS}\nheard"]
    assert (await heard(shell, agent.ref))[-1] == "heard"


async def test_a_closed_worker_still_knows_that_the_user_spoke_last(agent, shell) -> None:
    agent.join()
    agent.say("quick")
    await off(agent.until, "work", now="answer")
    agent.tell("leave", note=False)
    await asyncio.sleep(0.5)
    await shell.do("close-worker", agent.ref, "--no-save")
    assert (await heard(shell, agent.ref)) == [f"{CALLER_SPEAKS}\nheard"]


async def test_the_emergency_brake_lets_no_waiting_words_in(agent) -> None:
    agent.join()
    agent.say("build")
    await off(agent.until, "work", now="tool")
    number = agent.say("quick", "after")
    await off(agent.until, "waiting")
    agent.connector.tell({"kind": "stop", "id": "7", "scope": "everything"})
    await off(agent.until, "returned", id=number)
    await off(agent.until, "stopped", id="7", ok=True)
    await asyncio.sleep(0.5)
    assert records.find_open(agent.ref).state == "waiting"


async def test_leaving_gives_waiting_words_back(agent) -> None:
    agent.join()
    agent.say("build")
    await off(agent.until, "work", now="tool")
    number = agent.say("quick", "after")
    agent.tell("leave", note=False)
    assert "You left" in (await off(agent.until, "returned", id=number))["why"]
    # What runs goes on, and is not told any more.
    assert [message["kind"] for message in await off(agent.rest)] in ([], ["here"])
    assert records.find_open(agent.ref).state == "working"


async def test_only_the_question_that_stands_there_is_answered(agent) -> None:
    agent.join()
    agent.say("push")
    asked = (await off(agent.until, "question"))["question"]
    agent.tell("answer", question="another", allow=True)
    refused = await off(agent.until, "refused")
    assert (refused["code"], refused["question"]) == ("over", "another")
    agent.say(MAP, "interrupt")
    assert (await off(agent.until, "question"))["question"] is None
    agent.tell("answer", question=asked["id"], allow=True)
    assert (await off(agent.until, "refused"))["question"] == asked["id"]


async def test_a_yes_of_the_user_holds_once(agent, shell) -> None:
    agent.join()
    agent.say("ask")
    asked = (await off(agent.until, "question"))["question"]
    agent.tell("answer", question=asked["id"], allow=True)
    decision = json.loads((await off(agent.until, "reply", earlier=None))["text"])
    while "behavior" not in decision:
        decision = json.loads((await off(agent.until, "reply"))["text"])
    assert (decision["behavior"], decision["updatedPermissions"]) == ("allow", [])
    assert not records.find_open(agent.ref).has_extra


async def test_the_id_stays_when_the_session_gets_a_new_one(agent) -> None:
    agent.join()
    agent.say("/clear")
    await off(agent.until, "work", now="answer")
    (worker,) = records.open_workers()
    assert worker.session_ref != agent.ref
    agent.say("quick")
    await off(agent.until, "reply", text="Done.")
    assert {message.get("agent", agent.ref) for message in await off(agent.rest)} == {agent.ref}
    agent.tell("leave", note=False)
    here = await off(agent.connector.next_of, "here")
    while here["agents"][0]["id"] == agent.ref:
        here = await off(agent.connector.next_of, "here")
    assert here["agents"][0]["id"] == worker.session_ref


async def test_an_agent_that_ends_says_so_before_it_is_gone(agent) -> None:
    agent.join()
    agent.say("die")
    kinds = []
    while (message := await off(agent.connector.next))["kind"] != "here" or message["agents"]:
        kinds.append(message["kind"])
    assert kinds[-1] == "left"
    agent.say("hello")
    assert (await off(agent.until, "returned"))["agent"] == agent.ref
    agent.tell("join")
    assert (await off(agent.until, "refused"))["code"] == "closed"


async def test_the_page_ends_with_the_whole_question(agent, claude_home) -> None:
    agent.tell("page")
    assert (await off(agent.until, "refused"))["to"] == "page"
    agent.join()
    agent.say("push")
    await off(agent.until, "question")
    agent.tell("page")
    refused = await off(agent.until, "refused")
    assert (refused["code"], "nothing to read" in refused["why"]) == ("failed", True)
    write_session(claude_home, agent.ref, "I push it now.")
    agent.tell("page")
    ready = await off(agent.until, "page_ready")
    page = Path(ready["path"]).read_text(encoding="utf-8")
    assert page.index("I push it now.") < page.index("Bash: git push")


class Held:
    """A line without a connection."""

    def __init__(self) -> None:
        self.said: list[dict] = []
        self.heard: queue.Queue = queue.Queue()

    def send(self, message: dict) -> None:
        self.said.append(message)

    def receive(self, seconds: float) -> None:
        pass

    def __iter__(self):
        return iter(self.heard.get, None)


def test_what_it_said_before_it_was_opened_is_told_too(keep, claude_home) -> None:
    write_session(claude_home, REF, "First.", "The lights are open.")
    keeper, line = keep(), Held()
    line.heard.put(None)
    keeper.talk(line)
    assert line.said[:2] == [
        {"kind": "joined"},
        {"kind": "reply", "text": "The lights are open.", "earlier": True},
    ]


def test_the_hour_does_not_count_while_the_user_is_there(keep) -> None:
    clock = Clock()
    keeper, line = keep(now=clock), Held()
    turn(keeper, "hello")
    talk = threading.Thread(target=keeper.talk, args=(line,), daemon=True)
    talk.start()
    until(lambda: [message["kind"] for message in line.said] == ["joined", "reply"])
    clock.time += 3 * CLOSE_AFTER
    keeper.tick()
    line.heard.put({"kind": "say"})  # Not as agreed, so it is ignored.
    line.heard.put(None)
    talk.join(10)
    assert not keeper.worker.is_joined
    keeper.tick()
    assert not keeper.finished.is_set()
    clock.time += CLOSE_AFTER
    keeper.tick()
    assert keeper.finished.is_set()


def test_a_second_program_is_refused(keep) -> None:
    keeper, first, second = keep(), Held(), Held()
    threading.Thread(target=keeper.talk, args=(first,), daemon=True).start()
    until(lambda: keeper.worker.is_joined)
    keeper.talk(second)
    assert [message["kind"] for message in second.said] == ["refused", "end"]
    assert keeper.worker.is_joined
    first.heard.put(None)


def edit(size: int) -> dict:
    return {"file_path": "/x/login.ts", "old_string": "a\nb", "new_string": "c" * size}


async def test_a_long_question_is_whole_for_the_user_and_short_for_the_terminal(
    agent, shell
) -> None:
    scripts = {"edit": [["call", "Edit", edit(5000)], ["end", "ok"]]}
    await shell.ask(agent.ref, f"learn {json.dumps(scripts)}")
    await shell.ask(agent.ref, "edit")
    whole = "Edit: /x/login.ts\n-a\n-b\n+" + "c" * 5000
    question = records.find_open(agent.ref).question
    assert question["text"] == "Edit: /x/login.ts"
    assert "question:   Edit: /x/login.ts\n            -a\n            -b\n" in shell.out
    missing = f"missing:    {len(whole) - 3000:,} more characters"
    assert missing in shell.out and f"einherjar wait {agent.ref} --whole" in shell.out
    await shell.do("wait", agent.ref, "--whole")
    assert "c" * 5000 in shell.out and "missing:" not in shell.out
    await shell.do("ask-user", agent.ref, question["id"])
    shown = (await off(agent.until, "question"))["question"]
    assert (shown["text"], shown["whole"], shown["for"]) == (whole, True, "show")


async def test_nobody_allows_what_was_too_long_to_be_seen(agent, shell) -> None:
    scripts = {"edit": [["call", "Edit", edit(_MOST)], ["end", "ok"]]}
    await shell.ask(agent.ref, f"learn {json.dumps(scripts)}")
    agent.join()
    agent.say("edit")
    asked = (await off(agent.until, "question"))["question"]
    assert (asked["whole"], len(asked["text"])) == (False, _MOST)
    agent.tell("answer", question=asked["id"], allow=True)
    assert (await off(agent.until, "refused"))["code"] == "failed"
    agent.tell("answer", question=asked["id"], allow=False)
    assert (await off(agent.until, "question"))["question"] is None


# --- the note ----------------------------------------------------------------------------------

NOTED = {"text": "He wants the other map.", "changed": ["Map: the other one instead of the first"]}


async def teach(shell: Shell, agent: Talking, **scripts) -> None:
    await shell.ask(agent.ref, f"learn {json.dumps(scripts)}", theme="build the arena")


async def test_the_talk_with_a_note_word_for_word(agent, shell) -> None:
    await teach(shell, agent, note=[["end", f"```json\n{json.dumps(NOTED)}\n```"]])
    lines = CONTRACT["conversation_with_note"]
    # This agent has spoken before, and its turn has an end.
    reply = '> {"kind": "reply", "agent": "aa75", "text": "Done.", "earlier": true}'
    began = [
        '> {"kind": "work", "agent": "aa75", "now": "began", "seconds": 0}',
        '> {"kind": "work", "agent": "aa75", "now": "his"}',
        '> {"kind": "reply", "agent": "aa75", "text": "Done."}',
        '> {"kind": "work", "agent": "aa75", "now": "answer"}',
    ]
    await teach(shell, agent, **{MAP: SCRIPTS["quick"]})
    await shell.ask(agent.ref, "quick")
    await play([*lines[:2], reply, *lines[2:4], *began, *lines[4:]], agent)
    # Nobody else hears of it, and nothing of it counts as said.
    assert [message["kind"] for message in await off(agent.rest)] in ([], ["here"], ["here"] * 2)
    assert (await shell.do("wait", agent.ref)).out.splitlines()[1] == "status:     idle"
    agent.join()
    assert (await off(agent.until, "reply", earlier=True))["text"] == "Done."


async def test_the_note_waits_for_the_end_of_the_turn_and_the_agent_for_the_note(
    agent, tmp_path, shell
) -> None:
    await teach(shell, agent, note=[["say", "x"], ["end", json.dumps(NOTED)]])
    _, task = begin(tmp_path, agent.ref, "push")
    await asyncio.wait_for(task, 20)
    agent.join()
    await off(agent.until, "question")
    agent.tell("leave", note=True, id="n1")
    await asyncio.sleep(0.5)
    asked = records.find_open(agent.ref).question["id"]
    await shell.do("allow", agent.ref, asked)
    assert shell.reply == "Pushed."
    # The note is written now. This is not refused, and comes after it.
    said = await heard(shell, agent.ref)
    assert (said[-2:], shell.code) == (["note", "heard"], 0)
    note = await off(agent.until, "note")
    assert (note["id"], note["text"], note["changed"]) == ("n1", NOTED["text"], NOTED["changed"])


@pytest.mark.parametrize("end", ["stop", "die", "ask", "error"])
async def test_a_note_that_does_not_come_is_said_once(agent, shell, end) -> None:
    steps = {
        "stop": [["hang"]],
        "die": [["die"]],
        "ask": [["ask", "ls"], ["end", ""]],
        "error": [["end", "it failed", "error_max_turns"]],
    }
    await teach(shell, agent, note=steps[end])
    agent.join()
    agent.say("quick")
    await off(agent.until, "work", now="answer")
    agent.tell("leave", note=True, id="n1")
    if end == "stop":
        await asyncio.sleep(0.5)
        await shell.do("stop", agent.ref)
    came = []
    while not came or came[-1]["kind"] != "note":
        came.append(await off(agent.connector.next))
    assert (came[-1]["id"], came[-1]["text"], came[-1]["changed"]) == ("n1", None, None)
    # Before the agent is gone from the list, and without a question.
    assert all(message["agents"] for message in came if message["kind"] == "here")
    later = await off(agent.rest)
    assert not [message for message in [*came[:-1], *later] if message["kind"] != "here"]


async def test_who_comes_back_sees_the_work_and_no_reply(agent, shell) -> None:
    await teach(shell, agent, note=[["say", "NOTE"], ["ask", "ls"], ["hang"]])
    agent.join()
    agent.say("quick")
    await off(agent.until, "work", now="answer")
    agent.tell("leave", note=True, id="n1")
    await asyncio.sleep(0.5)
    agent.tell("join")
    came = [await off(agent.next) for _ in range(3)]
    assert [message["kind"] for message in came] == ["joined", "reply", "work"]
    assert (came[1]["text"], came[2]["now"]) == ("Done.", "began")
    agent.say("quick", "interrupt")
    assert (await off(agent.until, "note", id="n1"))["text"] is None
    await off(agent.until, "reply", text="Done.")
    agent.tell("leave", note=True, id="n2")
    await asyncio.sleep(0.5)
    agent.connector.tell({"kind": "stop", "id": "7", "scope": "everything"})
    assert (await off(agent.until, "note"))["id"] == "n2"


def test_a_note_that_takes_too_long_is_given_up(keep, monkeypatch) -> None:
    monkeypatch.setattr(talk_module, "NOTE_SECONDS", 0.3)
    keeper, line = keep(), Held()
    turn(keeper, f"learn {json.dumps({'note': [['hang']]})}")
    unsaved = keeper.worker.unsaved
    line.heard.put({"kind": "leave", "note": True, "id": "n1"})
    line.heard.put(None)
    # The connection stays until the note has had its answer.
    keeper.talk(line)
    until(lambda: keeper.worker.state == "waiting" and line.said[-1] == {"kind": "end"})
    kinds = [message["kind"] for message in line.said]
    assert kinds.count("note") == 1 and kinds[-2:] == ["note", "end"]
    assert keeper.worker.unsaved == unsaved
    assert turn(keeper, "hello")["text"] == "HELLO"


@pytest.fixture
def held(keep):
    """A keeper with the user, who is there already."""
    keeper, line = keep(), Held()
    scripts = {**SCRIPTS, "note": [["hang"]], "secret": [["say", "SECRET"], ["hang"]]}
    turn(keeper, f"learn {json.dumps(scripts)}")
    talk = threading.Thread(target=keeper.talk, args=(line,), daemon=True)
    talk.start()
    until(lambda: line.said and keeper.worker.is_joined)
    yield keeper, line
    line.heard.put(None)


@pytest.mark.parametrize("whose", ["caller", "user"])
def test_an_answer_while_the_note_is_written_never_waits_for_nobody(held, whose) -> None:
    keeper, line = held
    if whose == "user":
        line.heard.put({"kind": "say", "id": "1", "text": "quick"})
        until(lambda: line.said[-1] == {"kind": "work", "now": "answer"})
    line.heard.put({"kind": "leave", "note": True, "id": "n1"})
    until(lambda: keeper._owner == "note")
    # A subagent that works in the background since before the note.
    background = Question("r1", "Read", {"file_path": "/x/1"}, "", is_of_subagent=True)
    keeper.asked(background)
    asked = do(keeper, "wait")
    assert (asked["event"], asked["id"]) == ("question", background.id)
    answer = Later(keeper, "answer", question=background.id, allow=True).result()
    assert answer["event"] == "answered"
    assert keeper.worker.state == "working"
    # Nor does waiting hang once the note is there.
    wait = Later(keeper, "wait")
    do(keeper, "stop")
    assert wait.result()["event"] == "idle"


def finish_instead(keeper, text: str) -> None:
    """The turn ends by itself at the moment somebody stops it."""
    keeper._claude.interrupt = lambda: keeper.replied(Reply(text, REF))


def test_whoever_stops_it_never_gets_what_was_said_to_the_user(held) -> None:
    keeper, line = held
    line.heard.put({"kind": "say", "id": "1", "text": "secret"})
    until(lambda: {"kind": "reply", "text": "SECRET"} in line.said)
    finish_instead(keeper, "SECRET")
    answer, nobody_took_it = keeper.handle({"do": "stop"})
    nobody_took_it()
    assert (answer["event"], "SECRET" in json.dumps(answer)) == ("idle", False)
    line.heard.put({"kind": "leave", "note": False})
    until(lambda: not keeper.worker.is_joined)
    assert do(keeper, "wait")["event"] == "idle"


def test_a_stop_does_not_swallow_what_the_agent_is_owed(keep) -> None:
    keeper = keep()
    turn(keeper, "hello")
    keeper.busy()  # It goes on by itself, and nobody waits.
    finish_instead(keeper, "The build is done.")
    assert do(keeper, "stop")["event"] == "idle"
    assert do(keeper, "wait")["text"] == "The build is done."


@pytest.mark.parametrize(
    ("reply", "note"),
    [
        (json.dumps(NOTED), (NOTED["text"], NOTED["changed"])),
        ('Here: {"text": "a\nb", "changed": []} Bye', ("a\nb", [])),
        ('{"text": "He asked."}', ("He asked.", None)),
        ('{"text": "", "changed": ["Map: x"]}', ("Map: x", ["Map: x"])),
        ('{"text": "a", "changed": "none"}', ("a", None)),
        ("He wants the other map.", ("He wants the other map.", None)),
        ("", (None, None)),
        ("[1]", ("[1]", None)),
    ],
)
def test_what_a_note_says(reply: str, note: tuple) -> None:
    assert read_note(reply) == note


# --- keepers that cannot, or do not ------------------------------------------------------------


def serve(worker: records.OpenWorker, handle) -> link.Server:
    server = link.Server(worker.keeper, "", handle)
    threading.Thread(target=server.serve, daemon=True).start()
    return server


def test_an_older_worker_cannot_be_joined(connector: Running) -> None:
    ref = str(uuid.uuid4())
    worker = opened(ref, agent="unreal", state="waiting")
    server = serve(
        worker,
        lambda request: (
            {"event": "refused", "text": f"unknown request {request['do']!r}"},
            lambda: None,
        ),
    )
    try:
        hello(connector)
        Talking(connector, ref).tell("join")
        refused = connector.until("refused")
        assert (refused["code"], "older version" in refused["why"]) == ("older", True)
    finally:
        server.close()


def test_a_worker_that_does_not_react_is_not_joined(connector: Running) -> None:
    over, ref = threading.Event(), str(uuid.uuid4())
    server = serve(opened(ref, state="waiting"), lambda _: (over.wait(20) and {}, lambda: None))
    try:
        hello(connector)
        began = time.monotonic()
        Talking(connector, ref).tell("join")
        assert connector.until("refused")["code"] == "failed"
        assert time.monotonic() - began < 5
    finally:
        over.set()
        server.close()


# --- the talk on voice's own page, and the way home ---------------------------------------------

BRING = "Bring me back, nothing to report."
BYE = "You are on your way."
WAY = {
    BRING: [["asks to go", "nothing"], ["cached", 3600], ["say", BYE], ["end", BYE]],
    "back": [["asks to go", "note"], ["end", "Bye."]],
    "back, helper": [["asks to go", "note", "a1"], ["end", "Bye."]],
    "back, no": [["asks to go", "note"], ["hang"]],
    "build": [["cached", 300], ["say", "The arena is half built."], ["end", "Half."]],
}


@pytest.fixture
async def kept(shell: Shell, connector: Running, claude_home: Path) -> Talking:
    """An open agent whose session is written to its file, with a voice that knows the way home."""
    (claude_home.parent / "kept").mkdir()
    await shell.ask("unreal", "learn", theme="build the arena")
    ref = shell.ref
    await shell.ask(ref, f"learn {json.dumps(WAY)}", theme="build the arena")
    await shell.ask(ref, "build")
    hello(connector, can=["go_home"])
    return Talking(connector, ref)


def talked(messages: list[dict]) -> list[tuple]:
    return [
        (each["who"], each["text"].partition("{")[0].strip())
        for each in messages
        if each["kind"] == "said"
    ]


async def test_the_talk_on_the_page_and_the_way_home(kept: Talking, shell: Shell) -> None:
    kept.tell("join")
    cache = await off(kept.until, "cache")
    assert cache["lifetime"] == 300 and abs(cache["at"] / 1000 - time.time()) < 60
    kept.tell("history")
    before = []
    while (message := await off(kept.next))["kind"] != "history_ready":
        before.append(message)
    said = talked(before)
    assert said[-2:] == [("other", "build"), ("agent", "The arena is half built.")]
    first = [each for each in before if each["kind"] == "said"][-1]
    assert abs(first["at"] / 1000 - time.time()) < 60

    kept.say(BRING, spoken=True)
    after = []
    while (message := await off(kept.next))["kind"] != "go_home":
        after.append(message)
    assert message["report"] == "nothing"
    # All that was said is on the page before they go, and without what was put around it.
    assert talked(after) == [("user", BRING), ("agent", BYE)]
    words = next(each for each in after if each["kind"] == "said")
    assert words["spoken"] and words["number"] > first["number"]
    assert next(each for each in after if each["kind"] == "cache")["lifetime"] == 3600
    kept.tell("leave", id="9", note=False)
    assert not [each for each in kept.rest() if each["kind"] in ("said", "note")]
    await shell.ask(kept.ref, "tools")
    assert "They go back when this reply has ended" in shell.reply


async def test_the_page_goes_on_with_a_new_session_and_again_from_the_start(kept: Talking) -> None:
    kept.join()
    kept.tell("history")
    await off(kept.until, "history_ready")
    kept.say("/clear")
    await off(kept.until, "work", now="answer")
    kept.say("quick words")
    said = await off(kept.until, "said", who="user")
    assert said["text"] == "quick words"
    kept.tell("history")
    again = await off(kept.until, "said")
    assert again["number"] == 1 and again["text"] == "quick words"


async def test_nobody_brings_home_who_did_not_ask(kept: Talking, shell: Shell) -> None:
    await shell.ask(kept.ref, "back")  # The agent who started it.
    kept.join()
    await off(kept.rest)
    assert not [each for each in kept.rest() if each["kind"] == "go_home"]
    kept.say("back, no")
    await off(kept.until, "arrived")
    await asyncio.sleep(0.3)
    kept.tell("stop", id="7", scope="reply")
    assert not [each for each in await off(kept.rest) if each["kind"] == "go_home"]
    kept.tell("leave", id="9", note=False)
    await shell.ask(kept.ref, "tools")
    answers = [each["content"][0]["text"][:16] for each in json.loads(shell.reply)[2]]
    assert answers == ["Nothing was done", "They go back whe"]


async def test_a_voice_that_does_not_know_the_way_gets_no_word_of_it(
    shell: Shell, connector: Running
) -> None:
    await shell.ask("unreal", "learn")
    talk = Talking(connector, shell.ref)
    await shell.ask(talk.ref, f"learn {json.dumps(WAY)}")
    hello(connector)
    talk.join()
    talk.say("back")
    assert not [each for each in await off(talk.rest) if each["kind"] == "go_home"]
    talk.tell("leave", id="9", note=False)
    await shell.ask(talk.ref, "heard")
    assert "bring them back" not in shell.reply
    await shell.ask(talk.ref, "tools")
    offered, answers = json.loads(shell.reply)[1:]
    assert [each["name"] for each in offered["tools"]] == ["bring_user_back"]
    assert answers[0]["isError"] and "/talk --switch home" in answers[0]["content"][0]["text"]


async def test_a_late_way_home_is_not_that_of_the_next_talk(kept: Talking) -> None:
    kept.join()
    kept.tell("history")
    await off(kept.until, "history_ready")
    kept.say("back")  # Its last word does not come into the file, so the connector looks for it.
    await off(kept.until, "work", now="answer")
    kept.tell("leave", id="9", note=False)
    kept.tell("join")
    await off(kept.until, "joined")
    assert not [each for each in await off(kept.rest, 1.5) if each["kind"] == "go_home"]


async def test_a_long_session_is_not_mixed_into_the_next_talk(
    kept: Talking, claude_home: Path
) -> None:
    file = claude_home.parent / "kept" / f"{kept.ref}.jsonl"
    row = {"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 300}]}}
    with file.open("a", encoding="utf-8") as more:
        more.write(f"{json.dumps(row)}\n" * 8000)
    kept.join()
    kept.tell("history")
    await off(kept.until, "said")
    kept.tell("leave", id="9", note=False)
    kept.tell("join")
    await off(kept.until, "joined")
    kept.tell("history")
    numbers = []
    while (message := await off(kept.next))["kind"] != "history_ready":
        numbers += [message["number"]] if message["kind"] == "said" else []
    assert numbers[0] == 1 and len(numbers) > 8000
    assert numbers == sorted(set(numbers))


async def test_a_helper_of_the_worker_brings_nobody_home(kept: Talking, shell: Shell) -> None:
    kept.join()
    kept.say("back, helper")
    assert not [each for each in await off(kept.rest) if each["kind"] == "go_home"]
    kept.tell("leave", id="9", note=False)
    await shell.ask(kept.ref, "tools")
    assert "its helper" in json.loads(shell.reply)[2][-1]
