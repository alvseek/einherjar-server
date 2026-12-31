"""Each worker's own folder for temporary files."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_refs import A, B, C, known, opened
from test_worker_commands import Shell, shell  # noqa: F401 - `shell` is a fixture

from einherjar_cli.keeper import commands, records, temporary

DAY = 86400


def settings_of(args: list[str]) -> dict:
    return json.loads(args[args.index("--settings") + 1])["permissions"]


async def test_a_worker_has_its_own_folder_and_learns_of_it(shell, tmp_path, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "home"))
    ref = await shell.spawn("env TEMP")
    own = temporary.folder_of(ref)
    assert (shell.reply, own.is_dir(), own.name) == (str(own), True, ref[:13])
    assert records.read_known(ref).claude_home == str(tmp_path / "home")
    for name in ("TMP", "TMPDIR"):
        await shell.ask(ref, f"env {name}")
        assert shell.reply == str(own)
    await shell.ask(ref, "args")
    args = json.loads(shell.reply)
    assert settings_of(args)["additionalDirectories"] == [str(own)]
    assert str(own) in args[args.index("--append-system-prompt") + 1]
    # Files there go through the same rule as those of the project, so a way out of it still asks.
    assert "Read" in settings_of(args)["ask"] and "Write" in settings_of(args)["ask"]


async def test_the_folder_stays_with_the_session_and_no_other_gets_it(shell: Shell) -> None:  # noqa: F811
    ref = await shell.spawn("hello")
    (temporary.folder_of(ref) / "a.txt").write_text("a", encoding="utf-8")
    await shell.do("close-worker", ref)
    await shell.ask(ref, "env TEMP")
    assert (Path(shell.reply) / "a.txt").exists()
    await shell.spawn("args")
    (allowed,) = settings_of(json.loads(shell.reply))["additionalDirectories"]
    assert allowed != str(temporary.folder_of(ref))


async def test_a_definition_gives_no_folder(shell: Shell, tmp_path: Path) -> None:  # noqa: F811
    (tmp_path / "w.json").write_text('{"tools": []}', encoding="utf-8")
    ref = await shell.spawn("env TEMP", worker=str(tmp_path / "w.json"))
    assert shell.reply == os.environ.get("TEMP", "(not set)")
    assert not temporary.folder_of(ref).exists()


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "claude" / "projects" / "p").mkdir(parents=True)
    return tmp_path / "claude"


def used(ref: str, days_ago: float) -> Path:
    folder, then = temporary.folder_of(ref), time.time() - days_ago * DAY
    temporary.make(str(folder))
    (folder / "a.txt").write_text("a", encoding="utf-8")
    os.utime(folder, (then, then))
    return folder


def test_a_folder_goes_when_its_conversation_has_gone(home: Path) -> None:
    gone, kept, recent = (used(ref, 40) for ref in (A, B, C))
    known(A, last_work=time.time() - 40 * DAY, claude_home=str(home))
    known(B, claude_home=str(home))
    (home / "projects" / "p" / f"{B}.jsonl").touch()
    known(C, last_work=time.time() - 29 * DAY, claude_home=str(home))
    other = gone.parent / "notes"
    other.mkdir()
    temporary.clean(time.time())
    assert [each.exists() for each in (gone, kept, recent, other)] == [False, True, True, True]


def test_an_open_worker_and_an_unknown_home_keep_the_folder(home: Path) -> None:
    mine = used(A, 40)
    temporary.clean(time.time())
    assert mine.exists()  # Nothing is recorded of it.
    known(A)
    temporary.clean(time.time())
    assert mine.exists()  # Written by an older client.
    worker = opened(A)
    known(A, claude_home=str(home))
    temporary.clean(time.time())
    assert mine.exists()
    records.remove_open(worker.keeper)
    temporary.clean(time.time())
    assert not mine.exists()


def test_a_worker_of_another_claude_home_keeps_its_folder(home: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / "projects" / "p").mkdir(parents=True)
    (other / "projects" / "p" / f"{A}.jsonl").touch()
    (tmp_path / "gone").mkdir()
    long_ago = time.time() - 40 * DAY
    kept, removed, unknown = used(A, 40), used(B, 40), used(C, 40)
    known(A, last_work=long_ago, claude_home=str(other))
    known(B, last_work=long_ago, claude_home=str(other))
    known(C, last_work=long_ago, claude_home=str(tmp_path / "gone"))
    temporary.clean(time.time())
    assert [each.exists() for each in (kept, removed, unknown)] == [True, False, True]


def test_a_link_in_place_of_a_folder_is_not_followed(home: Path, tmp_path: Path) -> None:
    there = tmp_path / "there"
    there.mkdir()
    (there / "a.txt").write_text("a", encoding="utf-8")
    there.chmod(0o755)
    before = there.stat().st_mode
    mine = temporary.folder_of(A)
    mine.parent.mkdir(parents=True)
    link(there, mine)
    known(A, claude_home=str(home))
    temporary.clean(time.time() + 40 * DAY)
    assert (there.stat().st_mode, [path.name for path in there.iterdir()]) == (before, ["a.txt"])
    assert not os.path.lexists(mine)
    # Nor does a worker get what it leads to as its own.
    link(there, mine)
    assert temporary.sizes([A]) == {}
    temporary.make(str(mine))
    assert (mine.is_dir(), list(mine.iterdir()), len(list(there.iterdir()))) == (True, [], 1)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no rights on a folder's content")
def test_removing_changes_nothing_behind_a_link(home: Path, tmp_path: Path) -> None:
    there = tmp_path / "there"
    there.mkdir()
    mine = used(A, 40)
    (mine / "sub").mkdir()
    (mine / "sub" / "out").symlink_to(there, target_is_directory=True)
    (mine / "sub").chmod(0o500)
    before = there.stat().st_mode
    known(A, claude_home=str(home), last_work=1.0)
    temporary.clean(time.time() + 40 * DAY)
    assert (there.stat().st_mode, mine.exists()) == (before, False)


def link(to: Path, at: Path) -> None:
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(to)], check=True)
    else:
        at.symlink_to(to, target_is_directory=True)


def test_removing_and_counting_stop_at_a_link(home: Path, tmp_path: Path) -> None:
    there = tmp_path / "there"
    there.mkdir()
    (there / "big.txt").write_bytes(b"x" * 1000)
    mine = used(A, 0)
    link(there, mine / "out")
    (mine / "sub").mkdir()
    (mine / "sub" / "locked.txt").write_bytes(b"x" * 10)
    (mine / "sub" / "locked.txt").chmod(0o400)
    assert temporary.sizes([A, B]) == {A: 11}
    assert temporary.sizes([A], seconds=-1) == {}
    known(A, claude_home=str(home))
    temporary.clean(time.time() + 40 * DAY)
    assert (mine.exists(), (there / "big.txt").exists()) == (False, True)


async def test_the_list_names_a_large_folder(shell: Shell, monkeypatch) -> None:  # noqa: F811
    ref = await shell.spawn("hello")
    (temporary.folder_of(ref) / "a.bin").write_bytes(b"x" * 3_000_000)
    assert "temporary files" not in (await shell.do("workers")).out
    (row,) = json.loads((await shell.do("workers", "--json")).out)
    assert row["temp_bytes"] == 3_000_000
    monkeypatch.setattr(commands, "_MANY_BYTES", 1_000_000)
    await shell.do("workers")
    assert f"    temporary files: 3 MB in {temporary.folder_of(ref)}\n" in shell.out


@pytest.mark.skipif(sys.platform != "win32", reason="elsewhere it is the config directory")
def test_the_usual_place_stays_on_this_machine(tmp_path: Path, monkeypatch) -> None:
    # The usual folders of a made-up user: the real ones cannot be reached from a test.
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.delenv("EINHERJAR_CONFIG_DIR")
    usual = tmp_path / "Local" / "einherjar" / "temp" / "aa750f2d-1c5e"
    assert temporary.folder_of(A) == usual
    # A keeper gets the usual config directory by name.
    monkeypatch.setenv("EINHERJAR_CONFIG_DIR", str(tmp_path / "Roaming" / "einherjar"))
    assert temporary.folder_of(A) == usual
