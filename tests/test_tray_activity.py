"""Tray presentation comes from live local wait records, not from a second scheduler."""

import json
import os
import subprocess
import sys
import threading
import uuid
from importlib import import_module
from pathlib import Path

import pytest

from einherjar_cli.parent_warming import WarmingStatus
from einherjar_cli.tray import activity, windows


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
    assert status.tooltip(0) == "Einherjar: 2 workers running · Next warming check in 12 min"
    assert status.tooltip(720) == "Einherjar: 2 workers running · Next warming check due now"
    assert not stale.exists()

    second.unlink()
    first.write_text('{"sending": true}', encoding="utf-8")
    status = activity.read_activity(tmp_path, proc.get)
    assert status.warming
    assert status.tooltip(0) == "Einherjar: 1 worker running · Sending warming request"

    first.write_text("{}", encoding="utf-8")
    status = activity.read_activity(tmp_path, proc.get)
    assert not status.warming
    assert status.tooltip(0) == "Einherjar: 1 worker running"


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


def test_helper_updates_existing_icon_and_stops_after_the_last_wait(tmp_path, monkeypatch):
    helper = import_module("einherjar_cli.tray.__main__")
    states = iter(
        [
            activity.TrayStatus(1),
            activity.TrayStatus(2, 720),
            activity.TrayStatus(2, sending=True),
            activity.TrayStatus(0),
        ]
    )
    rendered = []

    class Icon:
        visible = False
        icon = None
        title = None

        def stop(self):
            rendered.append("stopped")

    icon = Icon()
    monkeypatch.setattr(helper, "read_activity", lambda root: next(states))
    monkeypatch.setattr(helper.time, "time", lambda: 0)
    monkeypatch.setattr(
        helper.time, "sleep", lambda seconds: rendered.append((icon.icon, icon.title, icon.visible))
    )
    helper._display(icon, tmp_path, {False: "blue", True: "yellow"})
    assert rendered == [
        ("blue", "Einherjar: 1 worker running", True),
        ("yellow", "Einherjar: 2 workers running · Next warming check in 12 min", True),
        ("yellow", "Einherjar: 2 workers running · Sending warming request", True),
        "stopped",
    ]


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
