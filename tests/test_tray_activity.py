"""Tray presentation comes from live local wait records, not from a second scheduler."""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import replace
from importlib import import_module
from pathlib import Path

import pytest

from einherjar_cli.keeper.records import OpenWorker
from einherjar_cli.parent_warming import WarmingStatus
from einherjar_cli.tray import activity, windows
from einherjar_cli.tray import workers as workers_menu
from einherjar_cli.tray.workers import view_shared, view_workers


@pytest.fixture(autouse=True)
def tray_is_wanted(no_real_claude, tmp_path):
    """The other tests run without icons; these are about them, with stand-ins for the desktop."""
    shutil.rmtree(tmp_path / "config")


def record(root: Path, pid: int, birth: int, **status) -> Path:
    path = root / f"{pid}-{birth}-{uuid.uuid4().hex}.json"
    path.write_text(json.dumps(status), encoding="utf-8")
    return path


def test_aggregate_counts_waits_and_uses_earliest_check(tmp_path):
    first = record(tmp_path, 41, 7, check_at=1000)
    second = record(tmp_path, 42, 8, check_at=720)
    stale = record(tmp_path, 43, 9, sending=True, check_at=1)
    proc = {41: 7, 42: 8, 43: 99}

    status = activity.read_activity(tmp_path, proc.get)
    assert status == activity.TrayStatus(2, 720)
    assert status.warming_text(0) == "Next warming check in 12 min"
    assert status.warming_text(720) == "Next warming check due now"
    assert not stale.exists()

    second.unlink()
    first.write_text('{"sending": true}', encoding="utf-8")
    status = activity.read_activity(tmp_path, proc.get)
    assert status.warming
    assert (status.workers, status.warming_text(0)) == (1, "Sending warming request")

    first.write_text("{}", encoding="utf-8")
    status = activity.read_activity(tmp_path, proc.get)
    assert not status.warming
    assert status.workers == 1

    first.write_text('{"has_keeper": true, "check_at": 60}', encoding="utf-8")
    assert activity.read_activity(tmp_path, proc.get) == activity.TrayStatus(0, 60)


@pytest.mark.parametrize("raise_in_wait", [False, True])
def test_wait_close_and_late_warming_cannot_restore_status(monkeypatch, tmp_path, raise_in_wait):
    published, release = threading.Event(), threading.Event()
    finished = threading.Event()
    active_path = []
    after_close = []

    def publish(self, path):
        active_path.append(path)
        path.write_text("{}", encoding="utf-8")
        published.set()
        release.wait(5)
        self.report(WarmingStatus(sending=True))
        after_close.append((self.stopped.is_set(), self.status.sending))

    original_run = activity._Publisher.run

    def run(self):
        try:
            original_run(self)
        finally:
            finished.set()

    monkeypatch.setattr(activity.sys, "platform", "win32")
    monkeypatch.setattr(activity, "desktop_session", lambda: 1)
    monkeypatch.setattr(activity, "process_birth", lambda pid: 42)
    monkeypatch.setattr(activity._Publisher, "_publish", publish)
    monkeypatch.setattr(activity._Publisher, "run", run)

    def wait():
        with activity.worker_tray_wait():
            assert published.wait(5)
            assert active_path[0].exists()
            if raise_in_wait:
                raise OSError("worker failed")

    try:
        if raise_in_wait:
            with pytest.raises(OSError):
                wait()
        else:
            wait()
        assert not finished.is_set()
    finally:
        release.set()
    assert finished.wait(5)
    assert after_close == [(True, False)]
    assert not active_path[0].exists()


@pytest.mark.skipif(os.name != "nt", reason="requires live Windows process handles")
def test_windows_identity_excludes_a_forcibly_ended_process(tmp_path):
    assert windows.process_birth(os.getpid()) is not None
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as child:
        try:
            birth = windows.process_birth(child.pid)
            assert birth is not None
            state = record(tmp_path, child.pid, birth)
            assert activity.read_activity(tmp_path).workers == 1
        finally:
            child.kill()
            child.wait(timeout=5)
    assert activity.read_activity(tmp_path).workers == 0
    assert not state.exists()


@pytest.mark.skipif(os.name != "nt", reason="requires Windows file sharing")
def test_status_cleanup_retries_after_a_reader_releases_the_file(tmp_path, monkeypatch):
    path = tmp_path / "status.json"
    path.write_text("{}", encoding="utf-8")
    retries = []
    with path.open("rb") as reader:

        def release_reader(delay):
            retries.append(delay)
            reader.close()

        monkeypatch.setattr(activity.time, "sleep", release_reader)
        activity._discard(path)
    assert retries
    assert not path.exists()


def worker(state: str = "waiting", kind: str = "spawn", task: str = "login fix", **more):
    asks = {"text": "Bash: git push", "reason": ""} if state == "asking" else None
    return OpenWorker(
        task + state, 1, 1, "key", "ref", "/x/invintiry", kind, task, state, asks, **more
    )


NONE, WARM = activity.TrayStatus(0), activity.TrayStatus(1, 720)


@pytest.mark.parametrize(
    "workers,status,image,title",
    [
        (["waiting"], NONE, "waiting", "Einherjar: 0 working, 1 waiting"),
        (["waiting", "working"], NONE, "running", "Einherjar: 1 working, 1 waiting"),
        ([], activity.TrayStatus(2), "running", "Einherjar: 2 working, 0 waiting"),
        (
            ["working"],
            WARM,
            "warming",
            "Einherjar: 2 working, 0 waiting · Next warming check in 12 min",
        ),
        (["working", "asking"], WARM, "asking", "Einherjar: login fix asks: Bash: git push"),
    ],
)
def test_the_picture_for_the_workers(workers, status, image, title):
    seen = view_workers([worker(state) for state in workers], status, 0)
    assert (seen.image, seen.title) == (image, title)


def test_the_shared_worker_has_an_icon_of_its_own():
    shared = worker("working", "shared", "count files")
    assert view_workers([shared], NONE, 0) is None
    assert view_shared([worker()]) is None
    seen = view_shared([worker(), shared])
    assert (seen.image, seen.title, seen.workers) == (
        "shared-working",
        "Shared worker: count files: working",
        (shared,),
    )
    assert view_shared([worker("waiting", "shared")]).image == "shared-waiting"
    assert view_shared([worker("asking", "shared")]).image == "asking"


def test_a_long_question_fits_the_icon():
    long = worker("asking", task="t" * 90)
    assert len(view_workers([long], NONE, 0).title) <= 127
    assert len(view_shared([worker("working", "shared", "t" * 300)]).title) <= 127


def test_the_icon_says_how_many_questions_are_open():
    asking = worker("asking", task="login fix")
    for more, words in ((0, "Read: a.png"), (2, "(1 of 3) Read: a.png")):
        one = replace(asking, question={"id": "1a", "text": "Read: a.png", "more": more})
        assert view_workers([one], NONE, 0).title == f"Einherjar: login fix asks: {words}"


class Icon:
    visible = False
    icon = None
    title = None

    def __init__(self):
        self.menus = 0

    def update_menu(self):
        self.menus += 1

    def stop(self):
        self.visible = False


def test_the_icon_follows_the_workers_and_leaves_with_the_last(monkeypatch):
    helper = import_module("einherjar_cli.tray.__main__")
    first, asking = worker("working"), worker("asking")
    views = iter(
        [
            view_workers([first], NONE, 0),
            view_workers([first], NONE, 0),
            view_workers([asking], NONE, 0),
            None,
        ]
    )
    icon, shown = Icon(), []
    monkeypatch.setattr(
        helper.time, "sleep", lambda _: shown.append((icon.icon, icon.visible, icon.menus))
    )
    helper._display(icon, lambda: next(views), {"running": "blue", "asking": "pink"})
    assert shown == [("blue", True, 1), ("blue", True, 1), ("pink", True, 2)]
    assert not icon.visible


@pytest.mark.skipif(os.name != "nt", reason="pystray is installed on Windows only")
def test_the_menu_offers_what_fits_each_worker(monkeypatch):
    helper = import_module("einherjar_cli.tray.__main__")
    done, icon = [], Icon()
    icon.workers = (worker("waiting", task="a"), worker("asking", task="b"))
    monkeypatch.setattr(workers_menu, "close", lambda each, say: done.append(("close", each.task)))
    monkeypatch.setattr(workers_menu, "force_quit", lambda each: done.append(("quit", each.task)))
    items = list(helper._menu(icon))
    assert [str(item.text) for item in items if item.text != "- - - -"] == [
        "a: waiting",
        "b: needs an answer",
        "Close all waiting",
        "Force quit all",
    ]
    first, second = ([str(line.text) for line in item.submenu.items] for item in items[:2])
    assert first == ["Read the conversation", "Close"]
    assert second == ["Bash: git push", "Read the conversation", "Force quit"]
    items[0].submenu.items[-1](icon)
    items[1].submenu.items[-1](icon)
    deadline = time.monotonic() + 5
    while len(done) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sorted(done) == [("close", "a"), ("quit", "b")]


def test_the_menu_says_how_long_a_worker_has_been_silent():
    quiet = worker("working", task="look at pictures", last_sign=1000, unfinished=("Read a",))
    line = "look at pictures: working"
    for minutes, words in ((4.9, line), (5, f"{line}, silent for 5 min")):
        assert workers_menu.menu_line(quiet, 1000 + minutes * 60) == words
    for other in (worker("working"), worker("asking", last_sign=1000)):
        assert "silent" not in workers_menu.menu_line(other, 9000)
    # The icon itself stays as it is.
    seen = view_workers([quiet], NONE, 9000)
    assert (seen.image, seen.title) == ("running", "Einherjar: 1 working, 0 waiting")


@pytest.mark.skipif(os.name != "nt", reason="pystray is installed on Windows only")
def test_the_menu_is_built_again_when_the_minutes_change(monkeypatch):
    helper = import_module("einherjar_cli.tray.__main__")
    quiet = worker("working", task="look at pictures", last_sign=1000)
    # Two looks in each of these minutes.
    moments = iter([minutes * 60 + 1000 for minutes in (1, 2, 54, 54.5, 55, 55.5)])
    now, icon, shown = [next(moments)], Icon(), []

    def pause(_):
        shown.append((icon.menus, next(iter(helper._menu(icon))).text))
        now[0] = next(moments, None)

    monkeypatch.setattr(helper.time, "time", lambda: now[0])
    monkeypatch.setattr(helper.time, "sleep", pause)
    look = lambda: view_workers([quiet], NONE, 0) if now[0] else None  # noqa: E731
    helper._display(icon, look, {"running": "blue"})
    line = "look at pictures: working"
    assert shown == [
        (1, line),
        (1, line),
        (2, f"{line}, silent for 54 min"),
        (2, f"{line}, silent for 54 min"),
        (3, f"{line}, silent for 55 min"),
        (3, f"{line}, silent for 55 min"),
    ]


def test_force_quit_ends_a_keeper_that_does_not_answer(monkeypatch):
    ended = []
    monkeypatch.setattr(workers_menu.link, "call", unreachable)
    monkeypatch.setattr(workers_menu.os, "kill", lambda pid, signal: ended.append(pid))
    monkeypatch.setattr(workers_menu.records, "process_birth", lambda pid: 2)
    workers_menu.force_quit(worker())
    assert ended == []  # Another process has that number now.
    monkeypatch.setattr(workers_menu.records, "process_birth", lambda pid: 1)
    workers_menu.force_quit(worker())
    assert ended == [1]


def unreachable(*_):
    raise workers_menu.link.NotReachable("gone")


def test_no_icon_where_the_user_wants_none(tmp_path, monkeypatch):
    monkeypatch.setenv("EINHERJAR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(activity.sys, "platform", "win32")
    monkeypatch.setattr(activity, "desktop_session", lambda: 1)
    started = []
    monkeypatch.setattr(activity, "ensure_helper", lambda *given: started.append(given))
    (tmp_path / "no-tray").touch()
    activity.show_icon("shared")
    assert started == []
    (tmp_path / "no-tray").unlink()
    activity.show_icon("shared")
    assert started == [((tmp_path / "tray" / "1" / "shared").resolve(), "shared")]


def test_no_desktop_does_not_attempt_to_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(windows, "shell_available", lambda: False)
    windows.ensure_helper(tmp_path)
    assert not list(tmp_path.iterdir())


def test_startup_coalesces_and_retries_after_helper_exit(tmp_path, monkeypatch):
    now = 100
    launched = []
    monkeypatch.setattr(windows, "shell_available", lambda: True)
    monkeypatch.setattr(windows, "launch_hidden", lambda *given: launched.append(given[-1]) or True)
    monkeypatch.setattr(windows.time, "monotonic", lambda: now)

    windows.ensure_helper(tmp_path)
    windows.ensure_helper(tmp_path)  # Another wait arrives while the helper is starting.
    assert launched == [tmp_path]

    now += 100
    with windows.claim_helper(tmp_path) as owner:
        assert owner
        windows.ensure_helper(tmp_path)
    assert launched == [tmp_path]

    windows.ensure_helper(tmp_path)
    assert launched == [tmp_path, tmp_path]
