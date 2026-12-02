"""The worker-wait clock, process ownership, and cancellation without provider calls."""

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from einherjar_cli import parent_warming as warming
from einherjar_cli.transport.parent_cache import ParentActivity


class Harness:
    def __init__(self, interval: float = 1500, lifetime: float = 1800) -> None:
        self.activity = ParentActivity("request-1", 10000, interval, lifetime, True)
        self.calls = 0
        self.hit = True

    def observe(self):
        return self.activity

    def warm(self, reserve_send):
        if not reserve_send():
            return False
        self.calls += 1
        return self.hit


@pytest.mark.parametrize("interval,lifetime", [(1500, 1800), (3300, 3600)])
def test_cadence_and_takeover_share_the_last_send(tmp_path, interval, lifetime):
    checkpoint = tmp_path / "attempt.json"
    stop = Event()
    owner = Harness(interval, lifetime)
    due = 10000 + interval
    assert warming._check_deadline(owner, checkpoint, stop, lambda: due - 1) == 1
    assert owner.calls == 0
    assert not checkpoint.exists()

    warming._check_deadline(owner, checkpoint, stop, lambda: due)
    assert owner.calls == 1
    assert warming._read_attempt(checkpoint).attempted_at == due

    successor = Harness(interval, lifetime)
    assert warming._check_deadline(successor, checkpoint, stop, lambda: due + 1) == interval - 1
    assert successor.calls == 0
    warming._check_deadline(successor, checkpoint, stop, lambda: due + interval)
    assert successor.calls == 1


def test_unresolved_busy_expired_and_new_ordinary_requests(tmp_path):
    checkpoint = tmp_path / "attempt.json"
    stop = Event()
    parent = Harness()
    parent.activity = replace(parent.activity, safe=False)
    warming._check_deadline(parent, checkpoint, stop, lambda: 11500)
    parent.activity = replace(parent.activity, safe=True)
    warming._check_deadline(parent, checkpoint, stop, lambda: 11800)
    parent.activity = None
    warming._check_deadline(parent, checkpoint, stop, lambda: 12000)
    assert parent.calls == 0

    parent.activity = ParentActivity("request-2", 11900, 1500, 1800, True)
    assert warming._check_deadline(parent, checkpoint, stop, lambda: 12000) == 1400
    assert parent.calls == 0
    warming._check_deadline(parent, checkpoint, stop, lambda: 13400)
    assert parent.calls == 1


@pytest.mark.parametrize("outcome", ["pending", "failed"])
def test_uncertain_or_failed_send_suspends_until_new_request(tmp_path, outcome):
    checkpoint = tmp_path / "attempt.json"
    stop = Event()
    parent = Harness()
    warming._save_attempt(checkpoint, warming.Attempt("request-1", 10000, 11500, outcome))
    warming._check_deadline(parent, checkpoint, stop, lambda: 11600)
    assert parent.calls == 0

    parent.activity = replace(parent.activity, request_id="request-2", requested_at=12000)
    warming._check_deadline(parent, checkpoint, stop, lambda: 13500)
    assert parent.calls == 1


def test_transport_error_records_failure_and_does_not_repeat(tmp_path, monkeypatch):
    checkpoint = tmp_path / "attempt.json"
    parent = Harness()
    stop = Event()

    def broken_ping(reserve_send):
        assert reserve_send()
        parent.calls += 1
        raise OSError("transient request refused")

    monkeypatch.setattr(parent, "warm", broken_ping)
    warming._check_deadline(parent, checkpoint, stop, lambda: 11500)
    assert warming._read_attempt(checkpoint).outcome == "failed"
    warming._check_deadline(parent, checkpoint, stop, lambda: 11501)
    assert parent.calls == 1


@pytest.mark.parametrize("ready_at", [11502.0, 11800.0])
def test_revalidation_uses_the_clock_at_send(tmp_path, monkeypatch, ready_at):
    checkpoint = tmp_path / "attempt.json"
    parent = Harness()
    now = 11500.0
    warm = parent.warm

    def after_revalidation(reserve_send):
        nonlocal now
        now = ready_at
        return warm(reserve_send)

    monkeypatch.setattr(parent, "warm", after_revalidation)
    warming._check_deadline(parent, checkpoint, Event(), lambda: now)
    if ready_at < 11800:
        assert parent.calls == 1
        assert warming._read_attempt(checkpoint).attempted_at == ready_at
    else:
        assert parent.calls == 0
        assert not checkpoint.exists()


def test_discovery_retries_only_until_it_resolves_or_is_cancelled(monkeypatch):
    waits = []
    parent = Harness()
    stop = Event()
    outcomes = iter([warming.ParentUnavailable(), parent, None])

    def discover(_stop):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(warming, "discover_parent", discover)
    monkeypatch.setattr(stop, "wait", waits.append)
    assert warming._wait_for_parent(stop) is parent
    assert warming._wait_for_parent(stop) is None
    assert waits == [warming._ACTIVITY_RECHECK]
    stop.set()
    assert warming._wait_for_parent(stop) is None


def test_corrupt_checkpoint_blocks_old_requests_only(tmp_path):
    checkpoint = tmp_path / "attempt.json"
    checkpoint.write_text("{partial", encoding="utf-8")
    os.utime(checkpoint, (11000, 11000))
    parent = Harness()
    stop = Event()
    warming._check_deadline(parent, checkpoint, stop, lambda: 11500)
    assert parent.calls == 0

    parent.activity = replace(parent.activity, request_id="new", requested_at=11200)
    warming._check_deadline(parent, checkpoint, stop, lambda: 12700)
    assert parent.calls == 1
    assert warming._read_attempt(checkpoint).request_id == "new"


@pytest.mark.parametrize("kill_owner", [False, True])
def test_lock_excludes_another_process_and_releases_on_exit(tmp_path, kill_owner):
    lock = tmp_path / "parent.lock"
    script = """
import sys
from einherjar_cli.parent_warming import _take_lock
with open(sys.argv[1], "a+b") as handle:
    assert _take_lock(handle)
    print("holding", flush=True)
    sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, str(lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as owner:
        try:
            assert owner.stdout.readline().strip() == "holding"
            with lock.open("a+b") as successor:
                assert not warming._take_lock(successor)
            if kill_owner:
                owner.kill()
            owner.communicate(timeout=10)
            with lock.open("a+b") as successor:
                assert warming._take_lock(successor)
        finally:
            if owner.poll() is None:
                owner.kill()


def test_opt_out_and_worker_exit_do_not_wait_for_a_live_ping(monkeypatch):
    started, release, finished = Event(), Event(), Event()
    cancellation = []

    def in_flight(stop, observer):
        cancellation.append(stop)
        started.set()
        release.wait(5)
        finished.set()

    monkeypatch.setattr(warming, "_run", in_flight)
    with warming.warm_parent_during_wait(False):
        assert not started.is_set()

    try:
        with warming.warm_parent_during_wait(True):
            assert started.wait(5)
            assert not cancellation[0].is_set()
        assert cancellation[0].is_set()
        assert not finished.is_set()
    finally:
        release.set()
    assert finished.wait(5)


def test_cancelled_before_due_never_sends(tmp_path: Path):
    stop = Event()
    stop.set()
    parent = Harness()
    checkpoint = tmp_path / "attempt.json"
    warming._check_deadline(parent, checkpoint, stop, lambda: 11500)
    assert parent.calls == 0
    assert not checkpoint.exists()


def test_tray_observes_the_real_deadline_and_send_boundary(tmp_path, monkeypatch):
    checkpoint = tmp_path / "attempt.json"
    parent, stop = Harness(), Event()
    observed = []
    assert warming._check_deadline(parent, checkpoint, stop, lambda: 11000, observed.append) == 500
    assert observed == [warming.WarmingStatus(check_at=11500)]

    def warm(reserve_send):
        assert not observed[-1].sending
        assert reserve_send()
        assert observed[-1].sending
        return True

    monkeypatch.setattr(parent, "warm", warm)
    warming._check_deadline(parent, checkpoint, stop, lambda: 11500, observed.append)
    assert observed[-2:] == [
        warming.WarmingStatus(sending=True),
        warming.WarmingStatus(check_at=13000),
    ]

    parent.activity = None
    warming._check_deadline(parent, checkpoint, stop, lambda: 12000, observed.append)
    assert observed[-1] == warming.WarmingStatus()


def test_failed_warming_and_unavailable_tray_do_not_change_retry(tmp_path):
    checkpoint, stop, parent = tmp_path / "attempt.json", Event(), Harness()
    parent.hit = False
    observed = []

    def report(status):
        observed.append(status)
        raise OSError("tray unavailable")

    assert warming._check_deadline(parent, checkpoint, stop, lambda: 11500, report) == 30
    assert parent.calls == 1
    assert warming._read_attempt(checkpoint).outcome == "failed"
    assert observed == [warming.WarmingStatus(sending=True), warming.WarmingStatus()]
    warming._check_deadline(parent, checkpoint, stop, lambda: 11501, report)
    assert parent.calls == 1
