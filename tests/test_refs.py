"""Workers by name, and the beginning of a session ref in place of the whole one."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import asdict

import pytest
from test_worker_commands import Shell, shell, working  # noqa: F401 - `shell` is a fixture

from einherjar_cli.cli import _main, build_parser, log_path
from einherjar_cli.keeper import records, refs
from einherjar_cli.keeper.records import KnownWorker, OpenWorker

A = "aa750f2d-1c5e-4b7a-9d3e-000000000001"
B = "aa75ffff-1c5e-4b7a-9d3e-000000000002"
C = "facade12-1c5e-4b7a-9d3e-000000000003"
OPENCODE = "ses_01ABcdef01234567890abcdef0"


def known(ref: str, **more) -> KnownWorker:
    worker = KnownWorker(ref, ".", more.pop("kind", "ask"), **more)
    records.write_known(worker)
    return worker


def opened(ref: str, **more) -> OpenWorker:
    """An open worker, held by this process."""
    pid = os.getpid()
    ids = dict(keeper=ref[:8], pid=pid, birth=records.process_birth(pid), key="", session_ref=ref)
    worker = OpenWorker(**ids, folder=".", kind="ask", **more)
    records.write_open(worker)
    known(ref, **{name: more[name] for name in ("task", "agent") if name in more})
    return worker


def test_a_beginning_that_fits_one_session_is_enough() -> None:
    opened(A)
    known(C)
    log_path(OPENCODE).parent.mkdir(parents=True)
    log_path(OPENCODE).write_text("x", encoding="utf-8")
    assert [refs.complete(typed) for typed in ("aa75", "AA750F2D-1", "facade", "ses_01AB")] == [
        A,
        A,
        C,
        OPENCODE,
    ]
    with pytest.raises(refs.RefError, match="no session"):
        refs.complete("ses_01ab")  # Capitals count in OpenCode's refs.


@pytest.mark.parametrize("length", [30, 33, 35])
def test_a_long_beginning_of_an_opencode_ref_is_no_whole_one(length: int) -> None:
    made_here = "ses_0123456789abcdef0123456789abcdef"
    log_path(made_here).parent.mkdir(parents=True)
    log_path(made_here).touch()
    assert refs.complete(made_here[:length]) == made_here
    log_path(made_here[:-1] + "0").touch()
    with pytest.raises(refs.RefError, match="fits 2 sessions"):
        refs.complete(made_here[:length])


def test_a_long_opencode_ref_that_nobody_recorded() -> None:
    assert refs.complete(OPENCODE) == OPENCODE  # OpenCode's own refs have this length.
    with pytest.raises(refs.RefError, match="no session on this machine"):
        refs.complete(OPENCODE + "123")


def test_a_whole_ref_needs_no_record() -> None:
    for ref in (A, A.upper(), OPENCODE, "ses_0123456789abcdef0123456789abcdef"):
        assert refs.complete(ref) == ref


def test_several_matches_are_named_and_a_closed_one_counts() -> None:
    opened(A, agent="software-architect", task="Names", state="working")
    known(B, task="count files", kind="spawn")
    with pytest.raises(refs.RefError) as caught:
        refs.complete("aa75")
    first, *rest = str(caught.value).splitlines()
    assert "fits 2 sessions" in first
    assert rest == [
        f"  {A}  working   software-architect: Names",
        f"  {B}  closed    count files",
    ]
    assert refs.complete("aa750") == A


def test_an_open_worker_whose_file_cannot_be_read_still_counts() -> None:
    worker = opened(A)
    known(B)
    (records.open_dir() / f"{worker.keeper}.json").write_text("{", encoding="utf-8")
    with pytest.raises(refs.RefError, match="fits 2 sessions"):
        refs.complete("aa75")


def test_a_long_list_is_cut() -> None:
    for number in range(12):
        known(f"aa75{number:04}-1c5e-4b7a-9d3e-000000000000")
    with pytest.raises(refs.RefError, match="fits 12 sessions(.|\n)*and 2 more"):
        refs.complete("aa75")


@pytest.mark.parametrize(
    ("typed", "why"),
    [
        ("aa7", "too short"),
        ("ses_", "too short"),
        ("", "too short"),
        ("bb75", "no session on this machine"),
        ("mentor", "is not a session ref"),
        ("aa75*", "is not a session ref"),
        (A + "0", "is not a session ref"),
    ],
)
def test_what_names_no_session_is_refused(typed: str, why: str) -> None:
    opened(A)
    with pytest.raises(refs.RefError, match=why):
        refs.complete(typed)


def test_an_agent_name_is_never_taken_for_a_session() -> None:
    opened(A)
    known(C)
    for name in ("mentor", "3d-modeler", "Backend Django", "ada", "decade"):
        assert refs.complete(name, may_be_agent=True) == name
    assert refs.complete("aa75", may_be_agent=True) == A
    # It could be both: starting a new agent and writing to a session are both wrong guesses.
    with pytest.raises(refs.RefError, match="can be an agent's name(.|\n)*facade12"):
        refs.complete("facade", may_be_agent=True)
    # A mistyped beginning must not start an agent of that name.
    for typed in ("aa76", "aa7"):
        with pytest.raises(refs.RefError):
            refs.complete(typed, may_be_agent=True)


def commands_with_a_session() -> list[str]:
    parser = build_parser()
    (sub,) = (each for each in parser._actions if isinstance(each, argparse._SubParsersAction))
    first = {
        name: next((a.dest for a in each._actions if not a.option_strings), None)
        for name, each in sub.choices.items()
    }
    assert set(first.values()) == {None, "ref", "target"}
    return [name for name, dest in first.items() if dest]


def test_every_command_that_takes_a_session_is_known_here() -> None:
    assert set(commands_with_a_session()) == {
        *("ask", "allow", "deny", "wait", "ask-user", "stop", "read"),
        *("close-worker", "result", "context", "wrap-up"),
    }


@pytest.mark.parametrize("command", commands_with_a_session())
async def test_no_command_guesses(command: str, monkeypatch, capsys) -> None:
    def reached(*args, **options):
        pytest.fail("it went on")

    monkeypatch.setattr("einherjar_cli.cli.ClientSettings.load", reached)
    monkeypatch.setattr("einherjar_cli.keeper.link.call", reached)
    opened(A, agent="mentor")
    known(B, task="other")
    more = ["--prompt", "hello"] if command == "ask" else []
    for typed, why in (("aa75", "fits 2 sessions"), ("bb75", "no session on this machine")):
        assert await _main(build_parser().parse_args([command, typed, *more])) == 1
        out, err = capsys.readouterr()
        assert (out, why in err) == ("", True)


async def test_result_takes_a_beginning(monkeypatch) -> None:
    asked = []

    async def result(ref: str, **options) -> int:
        asked.append(ref)
        return 0

    monkeypatch.setattr("einherjar_cli.cli.result", result)
    log_path(A).parent.mkdir(parents=True)
    log_path(A).write_text("the reply", encoding="utf-8")
    assert await _main(build_parser().parse_args(["result", "aa75"])) == 0
    assert asked == [A]


async def test_a_real_worker_is_answered_and_closed_by_its_beginning(shell: Shell) -> None:  # noqa: F811
    ref = await shell.spawn("ask")
    other = await shell.spawn("hello")
    short = next(ref[:n] for n in range(5, 36) if ref[:n] != other[:n])
    question = records.find_open(ref).question["id"]
    assert (await shell.do("ask-user", short, question)).code == 0
    assert ref in (await shell.do("wait", short)).out
    assert (await shell.do("allow", short, "another")).code == 1
    assert (await shell.do("allow", short, question)).code == 0
    job = asyncio.create_task(Shell(log_path(ref).parent).ask(ref, "long job"))
    await working(ref)
    assert ref in (await shell.do("stop", short)).out
    await job
    assert (await shell.do("close-worker", short)).out == "closed\n"
    assert [worker.session_ref for worker in records.open_workers()] == [other]
    assert "no open worker" in (await shell.do("stop", short)).err


async def test_an_agent_keeps_its_name_when_it_is_opened_again(shell: Shell) -> None:  # noqa: F811
    await shell.ask("Mentor", "hello", theme="read a book")
    ref = shell.ref
    await shell.do("workers")
    assert "  claude    ask     NOT SAVED" in shell.out and "  mentor: read a book  " in shell.out
    await shell.do("close-worker", ref, "--no-save")
    (row,) = json.loads((await shell.do("workers", "--json")).out)
    assert (row["state"], row["agent"], row["platform"]) == ("closed", "mentor", "claude")
    await shell.ask(ref, "hello", theme="next")
    assert (records.find_open(ref).agent, records.find_open(ref).task) == ("mentor", "next")


async def test_a_worker_without_an_agent_is_shown_by_its_task(shell: Shell) -> None:  # noqa: F811
    await shell.shared("hello", theme="count files")
    assert " min  count files  " in (await shell.do("workers")).out
    (row,) = json.loads((await shell.do("workers", "--json")).out)
    assert (row["agent"], row["platform"]) == (None, "claude")


async def test_files_of_an_older_client(shell: Shell) -> None:  # noqa: F811
    for worker, path in (
        (opened(A, task="Names"), records.open_dir() / f"{A[:8]}.json"),
        (known(C, task="closed one", last_work=9e9), records.known_dir() / f"{C}.json"),
    ):
        body = asdict(worker)
        del body["agent"], body["platform"]
        records.replace(path, body)
    assert "  claude    ask " in (await shell.do("workers")).out
    assert " min  Names  " in shell.out and " min  closed one  " in shell.out
    rows = json.loads((await shell.do("workers", "--json")).out)
    assert [(row["agent"], row["platform"]) for row in rows] == [(None, "claude")] * 2
    assert refs.complete("aa75") == A


def test_other_programs_find_what_they_read_in_the_file() -> None:
    question = {"id": "q", "text": "Write: a.txt", "reason": "", "more": 0}
    opened(A, agent="mentor", task="Names", state="asking", question=question, with_user=True)
    body = json.loads((records.open_dir() / f"{A[:8]}.json").read_text(encoding="utf-8"))
    assert (body["agent"], body["platform"]) == ("mentor", "claude")
    assert (body["state"], body["task"], body["folder"]) == ("asking", "Names", ".")
    assert (body["question"]["text"], body["with_user"]) == ("Write: a.txt", True)
