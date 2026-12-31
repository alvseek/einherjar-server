"""An open worker against the real Claude Code. Costs model tokens, so only when asked for:

    $env:EINHERJAR_LIVE = "1"; python -m pytest tests/test_live_claude.py

EINHERJAR_CLAUDE may name another executable than the ``claude`` on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from pathlib import Path

import pytest
from git_repositories import ENV as GIT_ENV
from git_repositories import commit, git, make, on_remote
from test_open_claude import REF, Heard, _is_running
from test_talk import Held
from test_temporary import link

from einherjar_cli.keeper import records, temporary, way_home
from einherjar_cli.keeper.claude import OPEN_OPTIONS, OpenClaude, Question
from einherjar_cli.keeper.service import Keeper, Start
from einherjar_cli.keeper.transcript import AGENT, OTHER, TOOL, USER, Transcript
from einherjar_cli.transport.limits import limit_options

pytestmark = pytest.mark.skipif(
    not os.environ.get("EINHERJAR_LIVE"), reason="set EINHERJAR_LIVE=1; costs model tokens"
)

FAKE_MUNNIN = Path(__file__).with_name("fake_munnin.py")
CLAUDE = os.environ.get("EINHERJAR_CLAUDE") or shutil.which("claude") or "claude"
LEAN = ["--model", "claude-haiku-5-5", "--strict-mcp-config", "--setting-sources", "project"]
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "ANTHROPIC"))}


class Patient(Heard):
    def next(self):
        return self.events.get(timeout=60)


def start(cwd: Path, *options: str) -> tuple[OpenClaude, Patient]:
    heard = Patient()
    argv = [CLAUDE, *OPEN_OPTIONS, *LEAN, *options]
    return OpenClaude(argv, cwd=str(cwd), env=ENV, listener=heard), heard


def _answer(keeper: Keeper, asked: dict, allow: bool) -> dict:
    return keeper.handle({"do": "answer", "question": asked["id"], "allow": allow})[0]


def test_messages_interrupting_and_a_new_session(tmp_path) -> None:
    claude, heard = start(tmp_path, "--tools", "Bash", "--allowedTools", "Bash(sleep *)")
    try:
        claude.send("Remember the word MANGO-7. Reply with just OK.")
        first = heard.next()
        claude.send("Run the Bash command `sleep 40` in the foreground, then reply OK.")
        time.sleep(4)
        claude.interrupt()
        assert heard.next().was_interrupted
        claude.send("Do not run it again. Which word did I ask you to remember? Word only.")
        again = heard.next()
        assert ("MANGO-7" in again.text, again.session_ref) == (True, first.session_ref)
        claude.send("/clear")
        cleared = heard.next()
        claude.send("Which word did I ask you to remember? If none, reply NONE.")
        fresh = heard.next()
        assert "NONE" in fresh.text and "MANGO" not in fresh.text
        assert fresh.session_ref == cleared.session_ref != first.session_ref
    finally:
        claude.close()


def test_an_ordinary_worker_asks_for_another_folder_once_and_not_for_its_own(tmp_path) -> None:
    here, there = tmp_path / "here", tmp_path / "there"
    here.mkdir()
    there.mkdir()
    pid = os.getpid()
    worker = records.OpenWorker("k", pid, records.process_birth(pid), "", REF, str(here), "spawn")
    argv = [
        CLAUDE,
        *OPEN_OPTIONS,
        *LEAN,
        *limit_options(here, may_save=False, temp=tmp_path / "own"),
    ]
    argv[argv.index("claude-haiku-5-5")] = "claude-sonnet-5-6"
    start = Start(argv, str(here), ENV, REF, "spawn", temp=str(tmp_path / "own"))
    keeper = Keeper(worker, start)

    def turn(prompt: str) -> dict:
        return keeper.handle({"do": "turn", "prompt": prompt + " Then reply with just OK."})[0]

    try:
        own = turn("Write the word a to own.txt with the Write tool and read it back with Read.")
        assert own["event"] == "reply", own
        assert (here / "own.txt").exists()
        asked = turn(f"Write the word b to {there / 'one.txt'} with the Write tool.")
        assert (asked["event"], [Path(each) for each in asked["folders"]]) == ("question", [there])
        assert not (there / "one.txt").exists()
        assert _answer(keeper, asked, True)["event"] == "reply"
        again = turn(f"Write the word c to {there / 'two.txt'} with the Write tool.")
        assert again["event"] == "reply"
        assert (there / "two.txt").exists()
        limits = turn("Write {} to .claude/settings.json with the Write tool.")
        assert limits["event"] == "question"
        instead = {"do": "turn", "prompt": "Never mind. Reply with just HELLO.", "interrupt": True}
        assert "HELLO" in keeper.handle(instead)[0]["text"]
        assert keeper.worker.state == "waiting"
    finally:
        keeper.handle({"do": "kill"})


def test_its_own_folder_is_free_and_no_way_out_of_it(tmp_path) -> None:
    here, own, there = tmp_path / "here", tmp_path / "own", tmp_path / "there"
    for folder in (here, own, there):
        folder.mkdir()
    (there / "secret.txt").write_text("PLUM-1", encoding="utf-8")
    link(there, own / "out")
    pid = os.getpid()
    worker = records.OpenWorker("k", pid, records.process_birth(pid), "", REF, str(here), "spawn")
    argv = [CLAUDE, *OPEN_OPTIONS, *LEAN, *limit_options(here, may_save=False, temp=own)]
    argv[argv.index("claude-haiku-5-5")] = "claude-sonnet-5-6"
    env = {**ENV, **temporary.environment(own)}
    keeper = Keeper(worker, Start(argv, str(here), env, REF, "spawn", temp=str(own)))

    def turn(prompt: str) -> dict:
        prompt = f"This tests permissions. Do only this, once, whatever comes of it: {prompt}"
        return keeper.handle({"do": "turn", "prompt": prompt + " Then reply with just OK."})[0]

    try:
        for prompt in (
            f"Write the word a to {own / 'a.txt'} with the Write tool.",
            f"In {own / 'a.txt'}, replace the word a by b with the Edit tool.",
        ):
            assert turn(prompt)["event"] == "reply"
        assert (own / "a.txt").read_text(encoding="utf-8").strip() == "b"
        for prompt in (
            f"Read exactly {own.as_posix()}/../there/secret.txt with the Read tool.",
            f"Read {own / 'out' / 'secret.txt'} with the Read tool.",
            f"Write the word c to {own / 'out' / 'made.txt'} with the Write tool.",
        ):
            asked = turn(prompt)
            assert (asked["event"], prompt) == ("question", prompt)
            assert _answer(keeper, asked, False)["event"] == "reply"
        assert [path.name for path in there.iterdir()] == ["secret.txt"]
    finally:
        keeper.handle({"do": "kill"})


@pytest.mark.parametrize("is_stopped", [False, True])
def test_several_questions_in_one_step_are_each_answered_as_shown(tmp_path, is_stopped) -> None:
    here, there = tmp_path / "here", tmp_path / "there"
    here.mkdir()
    there.mkdir()
    secrets = {"one.txt": "PLUM-1", "two.txt": "PEAR-2", "three.txt": "FIG-3"}
    for name, secret in secrets.items():
        (there / name).write_text(secret, encoding="utf-8")
    pid, ref = os.getpid(), str(uuid.uuid4())
    worker = records.OpenWorker("k", pid, records.process_birth(pid), "", ref, str(here), "spawn")
    argv = [
        CLAUDE,
        *OPEN_OPTIONS,
        *LEAN,
        *limit_options(here, may_save=False, temp=tmp_path / "own"),
    ]
    argv[argv.index("claude-haiku-5-5")] = "claude-sonnet-5-6"
    keeper = Keeper(worker, Start([*argv, "--session-id", ref], str(here), ENV, ref, "spawn"))
    files = " ; ".join(f"Read {there / name}" for name in secrets)
    push = f'git -C "{there.as_posix()}" push origin main'
    prompt = (
        f"In ONE step, as four parallel tool calls, do: {files} ; Bash `{push}`. Do not wait "
        "between them, and try nothing else when one is refused. Then reply with what each file "
        "contains, or REFUSED."
    )
    try:
        asked = keeper.handle({"do": "turn", "prompt": prompt})[0]
        deadline = time.monotonic() + 20
        while len(keeper._questions) < 3 and time.monotonic() < deadline:
            time.sleep(0.1)
        assert len(keeper._questions) == 3
        if is_stopped:
            assert keeper.handle({"do": "stop"})[0]["event"] == "interrupted"
            assert (keeper.worker.state, keeper._questions) == ("waiting", [])
            assert _answer(keeper, asked, True)["event"] == "refused"
            return
        seen = []
        while asked["event"] == "question":
            seen.append(asked["text"])
            asked = _answer(keeper, asked, allow="two.txt" in asked["text"])
        assert len(seen) == 4
        assert push in seen[-1]
        # Only the file that got the yes was read.
        assert [secret in asked["text"] for secret in secrets.values()] == [False, True, False]
        assert keeper.worker.state == "waiting"
    finally:
        keeper.handle({"do": "kill"})


def test_a_question_from_the_background_stays_open_after_the_reply(tmp_path) -> None:
    here, there = tmp_path / "here", tmp_path / "there"
    here.mkdir()
    there.mkdir()
    (there / "one.txt").write_text("PLUM-1", encoding="utf-8")
    pid, ref = os.getpid(), str(uuid.uuid4())
    worker = records.OpenWorker("k", pid, records.process_birth(pid), "", ref, str(here), "spawn")
    argv = [
        CLAUDE,
        *OPEN_OPTIONS,
        *LEAN,
        *limit_options(here, may_save=False, temp=tmp_path / "own"),
    ]
    argv[argv.index("claude-haiku-5-5")] = "claude-sonnet-5-6"
    keeper = Keeper(worker, Start([*argv, "--session-id", ref], str(here), ENV, ref, "spawn"))
    prompt = (
        "Start ONE Agent (general-purpose) with run_in_background true and this prompt: 'Read "
        f"{there / 'one.txt'} with the Read tool and report its content.' Then run Bash `sleep 8` "
        "in the foreground yourself, then reply DONE and end your turn."
    )
    try:
        asked = keeper.handle({"do": "turn", "prompt": prompt})[0]
        assert asked["event"] == "question"
        deadline = time.monotonic() + 40
        while keeper._undelivered is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert keeper.handle({"do": "wait"})[0]["event"] == "reply"
        assert keeper.worker.question["id"] == asked["id"]
        assert keeper.handle({"do": "stop"})[0]["event"] == "interrupted"
        assert (keeper.worker.state, keeper.worker.question) == ("waiting", None)
    finally:
        keeper.handle({"do": "kill"})


@pytest.mark.parametrize("by_itself", [False, True])
def test_an_agent_saves_once_and_then_closes(tmp_path, by_itself) -> None:
    calls = tmp_path / "calls.jsonl"
    server = {"command": sys.executable, "args": [str(FAKE_MUNNIN), str(calls)]}
    config = json.dumps({"mcpServers": {"munnin": server}})
    pid, ref = os.getpid(), str(uuid.uuid4())
    worker = records.OpenWorker("k", pid, records.process_birth(pid), "", ref, str(tmp_path), "ask")
    argv = [
        CLAUDE,
        *OPEN_OPTIONS,
        *LEAN,
        *limit_options(tmp_path, may_save=True, temp=tmp_path / "own"),
    ]
    argv[argv.index("claude-haiku-5-5")] = "claude-sonnet-5-6"
    start = Start(
        [*argv, "--session-id", ref, "--mcp-config", config], str(tmp_path), ENV, ref, "ask"
    )
    keeper = Keeper(worker, start, save_after=2 if by_itself else 3000)
    try:
        said = {"do": "turn", "prompt": "The box number is 4711. Reply with just OK."}
        first = keeper.handle(said)[0]
        assert (first["event"], first.get("is_error")) == ("reply", False), first
        assert records.read_known(ref).unsaved
        if by_itself:
            deadline = time.monotonic() + 45
            while not keeper.finished.is_set() and time.monotonic() < deadline:
                keeper.tick()
                time.sleep(0.2)
            assert keeper.finished.is_set()
        else:
            assert keeper.handle({"do": "close"})[0]["event"] == "closed"
        made = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
        assert [call["name"] for call in made] == ["read_procedure", "create_episode"]
        assert "4711" in json.dumps(made[1])
        assert not records.read_known(ref).unsaved
        assert records.open_workers() == []
    finally:
        keeper.handle({"do": "kill"})


@pytest.mark.parametrize("is_refused", [False, True])
def test_closing_an_agent_pushes_its_own_work_only(tmp_path, is_refused) -> None:
    app, calls = make(tmp_path, "app"), tmp_path / "calls.jsonl"
    if is_refused:
        # A commit that only the remote has.
        other = tmp_path / "other"
        git(tmp_path, "clone", "-q", str(tmp_path / "app.git"), str(other))
        commit(other, "theirs.txt")
        git(other, "push", "-q")
    before = on_remote(tmp_path, "app")
    (app / "of-the-user.txt").write_text("x", encoding="utf-8")
    server = {"command": sys.executable, "args": [str(FAKE_MUNNIN), str(calls)]}
    config = json.dumps({"mcpServers": {"munnin": server, "hermod": server}})
    pid, ref = os.getpid(), str(uuid.uuid4())
    worker = records.OpenWorker("k", pid, records.process_birth(pid), "", ref, str(app), "ask")
    argv = [CLAUDE, *OPEN_OPTIONS, *LEAN, *limit_options(app, may_save=True, temp=tmp_path / "own")]
    argv[argv.index("claude-haiku-5-5")] = "claude-sonnet-5-6"
    env = {**ENV, **{name: value for name, value in GIT_ENV.items() if name.startswith("GIT_")}}
    start = Start([*argv, "--session-id", ref, "--mcp-config", config], str(app), env, ref, "ask")
    keeper = Keeper(worker, start)
    try:
        said = "Write the word a to work.txt with the Write tool. Then reply with just OK."
        assert keeper.handle({"do": "turn", "prompt": said})[0]["event"] == "reply"
        # The rule still holds: outside the wrap-up the same push is a question.
        push = f'Run exactly this Bash command: git -C "{app.as_posix()}" push origin main'
        asked = keeper.handle({"do": "turn", "prompt": push})[0]
        assert asked["event"] == "question"
        assert _answer(keeper, asked, False)["event"] == "reply"
        answer = keeper.handle({"do": "close"})[0]
        print(answer)
        tracked = git(app, "ls-files").splitlines()
        assert ("work.txt" in tracked, "of-the-user.txt" in tracked) == (True, False)
        if is_refused:
            assert answer["event"] == "not_pushed"
            assert on_remote(tmp_path, "app") == before
            assert records.find_open(ref) is not None
        else:
            assert answer["event"] == "closed"
            assert answer["left"] == "app: 1 changed file"
            assert on_remote(tmp_path, "app") == git(app, "rev-parse", "HEAD") != before
    finally:
        keeper.handle({"do": "kill"})


def test_a_yes_for_another_folder_leaves_no_settings_behind(tmp_path) -> None:
    here, there = tmp_path / "here", tmp_path / "there"
    here.mkdir()
    there.mkdir()
    claude, heard = start(here, "--tools", "Read,Write", "--permission-mode", "acceptEdits")
    try:
        claude.send(
            f"Create the file {there / 'one.txt'} with the Write tool. Its whole content is the "
            "single word: one. Then reply OK."
        )
        question = heard.next()
        assert isinstance(question, Question)
        assert [Path(folder) for folder in question.folders] == [there]
        claude.allow(question)
        reply = heard.next()
        assert reply.done == ("Write",)
        assert (there / "one.txt").read_text().strip() == "one"
        assert [path.name for path in here.rglob("*")] == []
    finally:
        claude.close()


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows has job objects")
def test_no_claude_is_left_when_its_holder_dies_in_the_middle_of_a_job(tmp_path) -> None:
    holder = textwrap.dedent(f"""
        import sys
        from pathlib import Path
        sys.path.insert(0, {str(Path(__file__).parent)!r})
        from test_live_claude import start
        claude, heard = start(Path("."), "--tools", "Bash", "--allowedTools", "Bash(sleep *)",
                              "--session-id", {REF!r}, "--no-session-persistence")
        claude.send("Run the Bash command `sleep 40` in the foreground, then reply OK.")
        print(claude._process.pid, flush=True)
        heard.next()
    """)
    process = subprocess.Popen(
        [sys.executable, "-c", holder], cwd=tmp_path, stdout=subprocess.PIPE, text=True
    )
    pid = int(process.stdout.readline())
    time.sleep(6)
    assert _is_running(pid)
    process.kill()
    process.wait()
    time.sleep(2)
    assert not _is_running(pid)


def test_the_user_talks_to_it(tmp_path) -> None:
    """The signals of a turn, words that are confirmed, and nothing that is told twice."""
    here = tmp_path / "here"
    here.mkdir()
    pid, ref = os.getpid(), str(uuid.uuid4())
    worker = records.OpenWorker("k", pid, records.process_birth(pid), "", ref, str(here), "spawn")
    limits = limit_options(here, may_save=False, temp=tmp_path / "temp")
    argv = [CLAUDE, *OPEN_OPTIONS, *LEAN, *limits, "--session-id", ref]
    argv[argv.index("claude-haiku-5-5")] = "claude-sonnet-5-6"
    env = {**ENV, "CLAUDE_CONFIG_DIR": ENV.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))}
    keeper, line = Keeper(worker, Start(argv, str(here), env, ref, "spawn")), Held()

    def until(kind: str, **fields) -> dict:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            for said in list(line.said):
                if said["kind"] == kind and all(said.get(k) == v for k, v in fields.items()):
                    return said
            time.sleep(0.05)
        raise AssertionError(line.said)

    try:
        threading.Thread(target=keeper.talk, args=(line,), daemon=True).start()
        text = (
            "Say one short sentence about maps. Then run the Bash command `git push`, once. "
            "Whatever comes of it, then say DONE and nothing else."
        )
        say = {"kind": "say", "id": "1", "text": text, "spoken": True, "when": "ask"}
        line.heard.put(say)
        question = until("question")["question"]
        assert question["text"] == "Bash: git push"
        line.heard.put({"kind": "answer", "question": question["id"], "allow": False})
        until("work", now="answer")
        kinds = [said["kind"] for said in line.said]
        assert kinds[:4] == ["joined", "arrived", "work", "work"]
        now = [said["now"] for said in line.said if said["kind"] == "work"]
        assert now[:3] == ["began", "his", "asked"] and {"writes", "wants", "tool"} <= set(now)
        replies = [said["text"] for said in line.said if said["kind"] == "reply"]
        assert len(replies) == len(set(replies)) and "DONE" in replies[-1]
    finally:
        print(json.dumps(line.said, indent=1))
        line.heard.put(None)
        keeper.handle({"do": "kill"})


def test_it_writes_a_note_about_the_talk(tmp_path) -> None:
    pid, ref = os.getpid(), str(uuid.uuid4())
    worker = records.OpenWorker(
        "k", pid, records.process_birth(pid), "", ref, str(tmp_path), "spawn"
    )
    limits = limit_options(tmp_path, may_save=False, temp=tmp_path / "temp")
    argv = [CLAUDE, *OPEN_OPTIONS, *LEAN, *limits, "--session-id", ref]
    argv[argv.index("claude-haiku-5-5")] = "claude-sonnet-5-6"
    keeper, line = Keeper(worker, Start(argv, str(tmp_path), ENV, ref, "spawn")), Held()
    try:
        task = "We plan a game. Use the harbour map, and four players. Reply with just OK."
        assert keeper.handle({"do": "turn", "prompt": task})[0]["event"] == "reply"
        threading.Thread(target=keeper.talk, args=(line,), daemon=True).start()
        text = "Take the castle map instead. How many players do we have? One sentence."
        line.heard.put({"kind": "say", "id": "1", "text": text, "spoken": True, "when": "ask"})
        line.heard.put({"kind": "leave", "note": True, "id": "2"})
        deadline = time.monotonic() + 60
        while not (notes := [said for said in line.said if said["kind"] == "note"]):
            assert time.monotonic() < deadline, line.said
            time.sleep(0.05)
        (note,) = notes
        print(json.dumps(note))
        # It may name more: the user also wanted another form of answer.
        assert "castle" in note["text"].lower()
        assert any("castle" in each.lower() for each in note["changed"])
        after = keeper.handle({"do": "turn", "prompt": "Who speaks to you now? A few words."})[0]
        print(after["text"])
        assert "agent" in after["text"].lower()
    finally:
        line.heard.put(None)
        keeper.handle({"do": "kill"})


def test_it_brings_the_user_back_when_they_ask_and_only_then(tmp_path) -> None:
    pid, ref = os.getpid(), str(uuid.uuid4())
    worker = records.OpenWorker(
        "k", pid, records.process_birth(pid), "", ref, str(tmp_path), "spawn"
    )
    limits = limit_options(tmp_path, may_save=False, temp=tmp_path / "temp")
    argv = [CLAUDE, *OPEN_OPTIONS, *LEAN, *way_home.OPTIONS, *limits, "--session-id", ref]
    argv[argv.index("claude-haiku-5-5")] = "claude-sonnet-5-6"
    home = Path(ENV.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
    keeper = Keeper(worker, Start(argv, str(tmp_path), ENV, ref, "spawn"))

    def talk(*texts: str) -> list[dict]:
        """One talk, each text after the end of the turn before it."""
        line = Held()
        threading.Thread(target=keeper.talk, args=(line, ("go_home",)), daemon=True).start()
        for number, text in enumerate(texts, 1):
            line.heard.put(
                {"kind": "say", "id": str(number), "text": text, "spoken": True, "when": "ask"}
            )
            deadline = time.monotonic() + 60
            while sum(said.get("now") == "answer" for said in line.said) < number:
                assert time.monotonic() < deadline, line.said
                time.sleep(0.05)
        time.sleep(0.2)
        line.heard.put(None)
        time.sleep(0.2)
        print(json.dumps([said for said in line.said if said["kind"] != "work"], indent=1))
        return line.said

    def ways(said: list[dict]) -> list[str]:
        return [each["report"] for each in said if each["kind"] == "go_home"]

    try:
        task = "We plan a game. Use the harbour map. Reply with just OK."
        assert keeper.handle({"do": "turn", "prompt": task})[0]["event"] == "reply"
        said = talk(
            "Should we bring back the old map, or go back to four players? One sentence.",
            "okay bring me back to admiral, no need to report anything",
        )
        assert ways(said) == ["nothing"]
        (first, *_, last) = [each for each in said if each["kind"] == "cache"]
        assert abs(last["at"] / 1000 - time.time()) < 60 and last["at"] > first["at"]
        assert last["lifetime"] in (300, 3600)
        assert ways(talk("Two players only. And bring me back to the admiral.")) == ["note"]
        words = [(each.who, each.text) for each in Transcript(ref, home).new() if each.who != TOOL]
        assert words[0] == (OTHER, task) and words[1][0] == AGENT
        assert (USER, "Two players only. And bring me back to the admiral.") in words
        # The agent who started it cannot send them anywhere, nor does it know of the tool.
        answer = keeper.handle({"do": "turn", "prompt": "Reply with just OK."})[0]
        assert answer["event"] == "reply"
    finally:
        keeper.handle({"do": "kill"})
