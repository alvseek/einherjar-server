"""The commands for open workers, through real keepers and the stand-in for Claude."""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import time
import uuid
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from test_cli import SETTINGS, FakeRegistry

from einherjar_cli import cli
from einherjar_cli.cli import answer, ask, build_parser, shared_worker, spawn, wrap_up
from einherjar_cli.keeper import commands, link, records, refs
from einherjar_cli.state.pending import PendingBuffer

EPISODE = "mcp__munnin__prepend_episode_entry"


class Shell:
    """What the commands print and leave in the registry."""

    def __init__(self, tmp_path: Path) -> None:
        self.registry = FakeRegistry()
        self.common = dict(registry=self.registry, buffer=PendingBuffer(tmp_path / "p.jsonl"))
        self.code = None
        self.out = self.err = ""

    async def _run(self, command, *args, **options) -> Shell:
        out, err = io.StringIO(), io.StringIO()
        self.code = await command(*args, out=out, err=err, **self.common, **options)
        self.out, self.err = out.getvalue(), err.getvalue()
        return self

    async def spawn(self, prompt: str, **options) -> str:
        await self._run(spawn, prompt=prompt, settings=SETTINGS, **options)
        return self.ref

    async def ask(self, target: str, prompt: str, **options) -> Shell:
        return await self._run(ask, target, prompt=prompt, settings=SETTINGS, **options)

    async def shared(self, prompt: str, **options) -> Shell:
        return await self._run(shared_worker, prompt=prompt, settings=SETTINGS, **options)

    async def wrap_up(self, ref: str) -> Shell:
        return await self._run(wrap_up, ref, settings=SETTINGS)

    async def do(self, *line: str) -> Shell:
        """A command as typed."""
        args = build_parser().parse_args(line)
        try:
            cli.complete_refs(args)
        except refs.RefError as exc:
            self.code, self.out, self.err = 1, "", str(exc)
            return self
        if args.command in commands.ANSWERS:
            return await self._run(answer, args.ref, args)
        out, err = io.StringIO(), io.StringIO()
        self.code = await asyncio.to_thread(commands.run, args, out=out, err=err)
        self.out, self.err = out.getvalue(), err.getvalue()
        return self

    @property
    def ref(self) -> str:
        return self.out.splitlines()[0].removeprefix("ref:").strip()

    @property
    def reply(self) -> str:
        return self.out.split("-" * 60 + "\n", 1)[1].rstrip("\n")


@pytest_asyncio.fixture
async def shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("EINHERJAR_PLATFORM", "claude")
    monkeypatch.chdir(tmp_path)
    yield Shell(tmp_path)
    # A test that fails in the middle of a job would wait for that job.
    for worker in records.open_workers():
        with suppress(link.NotReachable):
            link.call(worker.keeper, worker.key, {"do": "kill"})


async def working(ref: str) -> None:
    deadline = time.monotonic() + 10
    while getattr(records.find_open(ref), "state", None) != "working":
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


async def test_a_worker_stays_open_for_the_next_message(shell: Shell) -> None:
    ref = await shell.spawn("remember", theme="look-up")
    first = records.find_open(ref)
    assert (first.kind, first.task, first.state) == ("spawn", "look-up", "waiting")
    await shell.ask(ref, "heard")
    assert json.loads(shell.reply) == ["remember", "heard"]
    assert records.find_open(ref).pid == first.pid
    assert [update[1] for update in shell.registry.updated] == ["completed", "completed"]


async def test_an_agent_awakens_and_is_an_ask_worker(shell: Shell) -> None:
    await shell.ask("Backend Django", "fix it")
    worker = records.find_open(shell.ref)
    assert (worker.kind, worker.unsaved) == ("ask", True)
    assert (worker.agent, worker.platform) == ("backend-django", "claude")
    assert "AWAKEN AS THE BACKEND-DJANGO AGENT" in shell.reply


async def test_a_busy_worker_refuses_and_can_be_redirected(shell: Shell, tmp_path: Path) -> None:
    ref = await shell.spawn("hello")
    other = Shell(tmp_path)
    first = asyncio.create_task(other.ask(ref, "long job", theme="login fix"))
    await working(ref)
    await shell.ask(ref, "hello")
    assert (shell.code, shell.err.splitlines()[0]) == (1, "this worker is working: login fix")
    await shell.ask(ref, "heard", interrupt=True)
    assert json.loads(shell.reply) == ["hello", "long job", "heard"]
    await first
    assert "interrupted" in other.out


async def test_stop_all_reaches_every_worker_and_leaves_them_open(shell: Shell, tmp_path) -> None:
    refs = [await shell.spawn("hello") for _ in range(2)]
    jobs = [asyncio.create_task(Shell(tmp_path).ask(ref, "long job")) for ref in refs]
    for ref in refs:
        await working(ref)
    await shell.do("stop", "--all")
    assert shell.code == 0
    assert shell.out.count("interrupted") == 2
    await asyncio.gather(*jobs)
    assert {worker.state for worker in records.open_workers()} == {"waiting"}
    assert (await shell.do("stop")).code == 1


async def test_a_question_is_answered_by_command(shell: Shell) -> None:
    ref = await shell.spawn("ask")
    assert "Write: /elsewhere/a.txt" in shell.out
    first = records.find_open(ref).question["id"]
    assert f"einherjar allow {ref} {first}" in shell.out
    await shell.do("workers")
    assert f"asks {first}: Write: /elsewhere/a.txt" in shell.out
    assert (await shell.do("ask-user", ref, first)).code == 0
    assert records.find_open(ref).with_user
    assert (await shell.do("allow", ref)).code == 1
    assert f"einherjar wait {ref}" in shell.err
    await shell.do("allow", ref, first)
    assert json.loads(shell.reply)["behavior"] == "allow"
    await shell.ask(ref, "ask")
    await shell.do("deny", ref, "not there")
    assert shell.code == 1  # The reason alone names no question.
    await shell.do("deny", ref, records.find_open(ref).question["id"], "not there")
    assert json.loads(shell.reply)["message"] == "not there"
    assert (await shell.do("allow", ref, first)).code == 1


def later(monkeypatch, minutes: float) -> None:
    """Let the list be asked for at a later time."""
    at = time.time() + minutes * 60
    monkeypatch.setattr(commands, "time", SimpleNamespace(time=lambda: at))


async def test_the_list_says_how_long_a_worker_has_been_silent(
    shell: Shell, tmp_path: Path, monkeypatch
) -> None:
    ref = await shell.spawn("hello")
    call = {"id": "1", "name": "Read", "input": {"file_path": "C:/shots/first.png"}}
    job = asyncio.create_task(
        Shell(tmp_path).ask(ref, f"hang {json.dumps([call])}", theme="look at pictures")
    )
    deadline = time.monotonic() + 15
    while not records.find_open(ref).unfinished:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    assert "silent" not in (await shell.do("workers")).out
    later(monkeypatch, 54.5)
    await shell.do("workers")
    assert "\n    working, silent for 54 min, unfinished: Read first.png\n" in shell.out
    await shell.do("stop", ref)
    await job
    assert "silent" not in (await shell.do("workers")).out


def put(state: str = "working", **more) -> records.OpenWorker:
    """A status file, held by this process."""
    pid = os.getpid()
    ids = dict(keeper="k1", pid=pid, birth=records.process_birth(pid), key="", session_ref="abc")
    worker = records.OpenWorker(**ids, folder=".", kind="spawn", state=state, **more)
    records.write_open(worker)
    return worker


@pytest.mark.parametrize(
    ("minutes", "unfinished", "line"),
    [
        (4.9, ("Read a",), None),
        (5.1, (), "    working, silent for 5 min"),
        (6.5, ("Read a", "Read b"), "    working, silent for 6 min, unfinished: Read a, Read b"),
        (
            90,
            ("Read a", "Read b", "Read c", "Read d", "Read e"),
            "    working, silent for 90 min, unfinished: Read a, Read b, Read c and 2 more",
        ),
    ],
)
async def test_when_silence_is_shown(shell: Shell, minutes, unfinished, line) -> None:
    put(last_sign=time.time() - minutes * 60, unfinished=unfinished)
    assert (await shell.do("workers")).out.splitlines()[1:] == ([line] if line else [])
    (row,) = json.loads((await shell.do("workers", "--json")).out)
    assert (row["silent_minutes"], row["unfinished"]) == (int(minutes), list(unfinished))


@pytest.mark.parametrize("state", ["waiting", "asking", "closing", "older keeper"])
async def test_other_workers_are_listed_as_before(shell: Shell, state: str) -> None:
    if state == "older keeper":
        worker = put()
        body = asdict(worker)
        del body["last_sign"], body["unfinished"]
        records.replace(records.open_dir() / f"{worker.keeper}.json", body)
    else:
        put(state, last_sign=time.time() - 7200, unfinished=("Read a",))
    assert len((await shell.do("workers")).out.splitlines()) == 1
    (row,) = json.loads((await shell.do("workers", "--json")).out)
    assert row["silent_minutes"] is None


async def test_several_questions_are_answered_one_after_the_other(shell: Shell) -> None:
    ref = await shell.spawn("several /x/1 /x/2 /x/3")
    deadline = time.monotonic() + 10
    while (records.find_open(ref).question or {}).get("more") != 2:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)
    await shell.do("workers")
    assert "Read: /x/1  (and 2 more behind it)" in shell.out
    first = records.find_open(ref).question["id"]
    await shell.do("allow", ref, first)
    assert "Read: /x/2" in shell.out and "behind it:  1 more" in shell.out
    assert (await shell.do("allow", ref, first)).code == 1
    second = records.find_open(ref).question["id"]
    await shell.do("deny", ref, second, "no")
    assert "Read: /x/3" in shell.out and "behind it" not in shell.out
    await shell.do("allow", ref, records.find_open(ref).question["id"])
    assert json.loads(shell.reply) == {"/x/1": "allow", "/x/2": "deny", "/x/3": "allow"}


async def test_a_worker_moves_with_its_conversation(shell: Shell, tmp_path: Path) -> None:
    here, there = tmp_path / "here", tmp_path / "there"
    here.mkdir()
    there.mkdir()
    ref = await shell.spawn("where", folder=str(here))
    assert Path(shell.reply.lower()) == Path(str(here).lower())
    first = records.find_open(ref)
    await shell.ask(ref, "where", folder=str(there))
    assert Path(shell.reply.lower()) == Path(str(there).lower())
    moved = records.find_open(ref)
    assert (moved.pid != first.pid, moved.kind) == (True, "spawn")
    await shell.ask(ref, "args")
    assert json.loads(shell.reply)[-1:] != [] and "--resume" in json.loads(shell.reply)
    assert (await shell.ask(ref, "hello", folder=str(tmp_path / "missing"))).code == 1


async def test_a_closed_worker_opens_again_as_it_was(shell: Shell, tmp_path: Path) -> None:
    here = tmp_path / "here"
    here.mkdir()
    ref = await shell.spawn("hello", folder=str(here), model="sonnet")
    assert (await shell.do("close-worker", ref)).out == "closed\n"
    assert records.find_open(ref) is None
    await shell.do("workers")
    assert "closed" in shell.out and ref in shell.out
    await shell.ask(ref, "args")
    args = json.loads(shell.reply)
    assert args[args.index("--model") + 1] == "sonnet"
    assert Path(records.find_open(ref).folder) == here


async def test_closing_an_agent_that_cannot_save(shell: Shell) -> None:
    await shell.ask("mentor", "hello")
    ref = shell.ref
    await shell.do("close-worker", ref)
    assert (shell.code, "it stays open" in shell.err) == (1, True)
    await shell.do("close-worker", ref, "--no-save")
    assert (shell.code, shell.out) == (0, "closed, not saved\n")
    await shell.do("close-worker", ref)
    assert (shell.code, f"einherjar wrap-up {ref}" in shell.err) == (1, True)
    await shell.wrap_up(ref)
    assert records.find_open(ref).kind == "ask"


async def test_only_an_agent_can_wrap_up(shell: Shell) -> None:
    ref = await shell.spawn("hello")
    assert (await shell.wrap_up(ref)).code == 1
    assert "no memory to save to" in shell.err


async def test_an_opencode_worker_has_neither_folder_nor_interrupt(shell: Shell) -> None:
    for option in ({"folder": "."}, {"interrupt": True}):
        assert (await shell.ask("ses_abc", "hello", **option)).code == 1
        assert "--folder and --interrupt" in shell.err


async def test_the_shared_worker_starts_each_task_afresh_in_the_same_claude(shell: Shell) -> None:
    await shell.shared("remember", theme="first")
    first, opened = shell.ref, records.find_open(shell.ref)
    assert opened.kind == "shared"
    await shell.ask(first, "heard")
    assert json.loads(shell.reply) == ["remember", "heard"]
    await shell.shared("heard", theme="second")
    assert json.loads(shell.reply) == ["heard"]
    second = records.find_open(shell.ref)
    assert (second.pid, second.session_ref != first) == (opened.pid, True)
    assert [row["session_ref"] for row in shell.registry.created][-1] == second.session_ref
    # The first task was put away. It goes on in a Claude of its own.
    await shell.ask(first, "args")
    args = json.loads(shell.reply)
    assert args[args.index("--resume") + 1] == first
    assert len(records.open_workers()) == 2


async def test_a_busy_shared_worker_refuses(shell: Shell, tmp_path: Path) -> None:
    await shell.shared("hello")
    ref, other = shell.ref, Shell(tmp_path)
    job = asyncio.create_task(other.ask(ref, "long job", theme="count files"))
    await working(ref)
    await shell.shared("hello")
    assert shell.code == 1
    assert "count files" in shell.err and "einherjar spawn" in shell.err
    await shell.do("stop", ref)
    await job


async def test_two_shared_tasks_at_once_open_only_one(shell: Shell, tmp_path: Path) -> None:
    shells = [shell, Shell(tmp_path)]
    await asyncio.gather(*(each.shared("hello") for each in shells))
    assert sorted(each.code for each in shells) == [0, 1]
    assert len(records.open_workers()) == 1


@pytest.mark.parametrize("change", ["folder", "model", "extra"])
async def test_the_shared_worker_opens_anew_when_it_must(
    shell: Shell, tmp_path: Path, change: str
) -> None:
    (tmp_path / "other").mkdir()
    await shell.shared("ask" if change == "extra" else "hello")
    first = records.open_workers()[0]
    if change == "extra":
        await shell.do("allow", first.session_ref, first.question["id"])
        assert records.open_workers()[0].has_extra
    options = {"folder": {"folder": str(tmp_path / "other")}, "model": {"model": "opus"}}
    await shell.shared("hello", **options.get(change, {}))
    (second,) = records.open_workers()
    assert second.pid != first.pid
    assert not second.has_extra
    assert Path(second.folder).name == ("other" if change == "folder" else tmp_path.name)


async def test_a_conversation_as_a_page(shell: Shell, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    opened = []
    monkeypatch.setattr(commands.webbrowser, "open", opened.append)
    ref = str(uuid.uuid4())
    assert (await shell.do("read", ref)).code == 1
    (tmp_path / "projects" / "x").mkdir(parents=True)
    tool = {"type": "tool_use", "name": "Read", "input": {"file_path": "a.txt"}}
    rows = [
        {"type": "user", "message": {"content": "Is 1 < 2? →"}},
        {"type": "assistant", "message": {"content": [tool, {"type": "text", "text": "Yes."}]}},
        {"type": "user", "isMeta": True, "message": {"content": "hidden"}},
    ]
    text = "\n".join(map(json.dumps, rows)) + '\n{"type": "assi'
    (tmp_path / "projects" / "x" / f"{ref}.jsonl").write_text(text, encoding="utf-8")
    await shell.do("read", ref)
    page = Path(shell.out.strip()).read_text(encoding="utf-8")
    assert "Is 1 &lt; 2? →" in page and "Yes." in page and "a.txt" in page
    assert "hidden" not in page
    assert opened == [Path(shell.out.strip()).as_uri()]


#: Runs in the page before its own script. It reads as a person would, over four loads of the page:
#: opened, refreshed further up with something new at the end, then from the bottom, then again new.
READER = """<script>
const step = Number(sessionStorage.step || 0), seen = JSON.parse(sessionStorage.seen || '[]')
const root = document.documentElement
const add = () => { const one = document.createElement('section')
  one.innerHTML = '<pre>new<br>new<br>new</pre>'; document.body.append(one) }
if (step > 0) add()
if (step > 1) add()
addEventListener('load', () => setTimeout(() => {
  const mark = document.getElementsByTagName('section')[20].getBoundingClientRect().top
  seen.push({ below: Math.round(root.scrollHeight - innerHeight - scrollY), mark, y: scrollY })
  sessionStorage.seen = JSON.stringify(seen)
  if (step === 2) return document.title = 'seen' + JSON.stringify(seen)
  sessionStorage.step = step + 1
  if (step === 0) { scrollBy(0, mark - 33); sessionStorage.mark = 33 }
  if (step === 1) scrollTo(0, root.scrollHeight)
  location.reload()
}, 50))
</script>"""


@pytest.mark.skipif(
    not os.environ.get("EINHERJAR_BROWSER"),
    reason="set EINHERJAR_BROWSER to a Chrome or Edge, which runs without a window",
)
def test_the_page_opens_at_the_newest_and_keeps_the_place(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "projects" / "x").mkdir(parents=True)
    rows = [{"type": "user", "message": {"content": f"{i}\n" * 5}} for i in range(60)]
    text = "\n".join(map(json.dumps, rows))
    (tmp_path / "projects" / "x" / "abc.jsonl").write_text(text, encoding="utf-8")
    page = commands.write_page("abc", "")
    body = page.read_text(encoding="utf-8")
    page.write_text(body.replace("<script>", READER + "<script>", 1), encoding="utf-8")
    options = ["--headless=new", "--disable-gpu", "--no-first-run", "--virtual-time-budget=5000"]
    result = subprocess.run(
        [
            os.environ["EINHERJAR_BROWSER"],
            *options,
            f"--user-data-dir={tmp_path / 'browser'}",
            "--dump-dom",
            page.as_uri(),
        ],
        capture_output=True,
        timeout=60,
    )
    dom = result.stdout.decode("utf-8", errors="replace")
    title = dom.partition("<title>seen")[2].partition("</title>")[0]
    assert title, dom[:300]
    opened, further_up, at_the_end = json.loads(title)
    assert opened["y"] > 1000 and opened["below"] <= 1
    assert abs(further_up["mark"] - 33) <= 1 and further_up["below"] > 1000
    assert at_the_end["below"] <= 1 and at_the_end["y"] > opened["y"]


class SilentRegistry(FakeRegistry):
    async def create_session(self, payload: dict) -> dict:
        await asyncio.sleep(60)


async def test_a_silent_registry_delays_nobody(shell: Shell, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "_REGISTRY_SECONDS", 0.2)
    shell.common["registry"] = SilentRegistry()
    started = time.monotonic()
    ref = await shell.spawn("hello")
    assert (shell.reply, time.monotonic() - started < 15) == ("HELLO", True)
    (left,) = shell.common["buffer"].read()
    assert (left["action"], left["status"], left["row"]["session_ref"]) == (
        "close",
        "completed",
        ref,
    )
    shell.common["registry"] = shell.registry
    await shell.ask(ref, "hello")
    assert shell.common["buffer"].read() == []
