"""The CLI flows, without a registry server or a real agent behind them."""

from __future__ import annotations

import io
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from einherjar_cli.cli import (
    WRAP_PROMPT,
    Target,
    _context_line,
    _main,
    append_reply,
    ask,
    awaken_prompt,
    build_parser,
    resolve_target,
    result,
    sessions,
    spawn,
    wrap_up,
)
from einherjar_cli.registry.client import RegistryError
from einherjar_cli.settings import ClientSettings
from einherjar_cli.state.pending import PendingBuffer
from einherjar_cli.transport.adapters import PlatformError, TurnRequest
from einherjar_cli.transport.session_context import ContextUsage

SETTINGS = ClientSettings(
    base_url="https://einherjar.example",
    issuer="https://auth.example",
    client_id="einherjar-cli",
    project_mcp_url="https://hermod.example/mcp",
)


@pytest.fixture(autouse=True)
def no_real_context_lookup(monkeypatch):
    monkeypatch.setattr("einherjar_cli.cli.read_context_usage", lambda ref: None)


class FakeRegistry:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.updated: list[tuple] = []
        self.rows: list[dict] = []

    async def create_session(self, row: dict) -> dict:
        self.created.append(row)
        return {"uuid": "u-1", **row}

    async def update_session(self, uuid: str, *, status: str, error: str | None = None) -> dict:
        self.updated.append((uuid, status, error))
        return {"uuid": uuid, "status": status}

    async def list_sessions(self, *, project=None, status=None) -> list[dict]:
        return self.rows


class DownRegistry(FakeRegistry):
    async def create_session(self, row: dict) -> dict:
        raise RegistryError("registry unreachable")


def runner_ok(request: TurnRequest) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["turn"], 0, stdout="hello from the agent\n", stderr="")


def runner_fail(request: TurnRequest) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["turn"], 1, stdout="", stderr="awakening failed\n")


def runner_raises(request: TurnRequest) -> subprocess.CompletedProcess:
    raise OSError("the platform CLI is not on PATH")


def test_a_ref_names_its_platform_and_a_name_is_new() -> None:
    assert resolve_target("3f8a2b1c-9d4e-4f7a-8e2b-5c6d9a1b4e7f") == Target(
        "claude", "resume", "3f8a2b1c-9d4e-4f7a-8e2b-5c6d9a1b4e7f"
    )
    assert resolve_target("ses_abc").platform == "opencode"
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setenv("EINHERJAR_PLATFORM", "opencode")
        target = resolve_target("Backend Django")
    finally:
        monkeypatch.undo()
    assert target.mode == "new" and target.platform == "opencode" and target.ref.startswith("ses_")


def test_the_awakening_names_the_served_overlay() -> None:
    text = awaken_prompt("backend-django", "Review the API", SETTINGS)
    assert "https://hermod.example/mcp" in text
    assert "backend-django" in text
    assert "Review the API" in text


@pytest.mark.parametrize("command", [["ask", "Backend Django"], ["spawn"]])
def test_warm_parent_flag_is_optional_on_both_commands(command) -> None:
    parser = build_parser()
    assert not parser.parse_args([*command, "--prompt", "review"]).warm_parent
    assert parser.parse_args([*command, "--prompt", "review", "--warm-parent"]).warm_parent


@pytest.mark.parametrize(
    "used,limit,expected",
    [
        (599_999, 900_000, "599,999 / 900,000 tokens (66.7%)"),
        (600_000, 900_000, "600,000 / 900,000 tokens (66.7%)"),
        (
            600_001,
            900_000,
            "600,001 / 900,000 tokens (66.7%); start a fresh session if more work is needed.",
        ),
    ],
)
def test_context_advice_uses_exact_tokens_not_rounded_percentage(used, limit, expected):
    assert _context_line(ContextUsage(used, limit)) == f"context:    {expected}"


@pytest.mark.parametrize("explicit", [True, False])
async def test_context_command_reads_explicit_ref_or_self_without_registry(
    monkeypatch, capsys, explicit
):
    monkeypatch.setenv("OPENCODE", "1")
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_self")
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("EINHERJAR_PLATFORM", "claude")
    monkeypatch.setattr(
        "einherjar_cli.cli.RegistryClient", lambda **kwargs: pytest.fail("opened fleet registry")
    )
    refs = []

    def read(ref):
        refs.append(ref)
        return ContextUsage(540_000, 1_000_000)

    monkeypatch.setattr("einherjar_cli.cli.read_context_usage", read)
    args = ["context", "ses_0123456789abcdef0123456789abcdef"] if explicit else ["context"]
    assert await _main(build_parser().parse_args(args)) == 0
    assert refs == ["ses_0123456789abcdef0123456789abcdef" if explicit else "ses_self"]
    assert capsys.readouterr().out == "context:    540,000 / 1,000,000 tokens (54.0%)\n"


async def test_context_command_refuses_to_guess_the_calling_session(monkeypatch, capsys):
    monkeypatch.delenv("OPENCODE_SESSION_ID", raising=False)
    assert await _main(build_parser().parse_args(["context"])) == 1
    assert "Pass a session ref." in capsys.readouterr().err


async def test_context_command_reports_an_unavailable_reading(capsys):
    assert (
        await _main(build_parser().parse_args(["context", "ses_0123456789abcdef0123456789abcdef"]))
        == 0
    )
    assert capsys.readouterr().out == "context:    unknown\n"


@pytest.mark.parametrize("target", [None, "Backend Django", "ses_existing"])
async def test_warming_wraps_the_shared_worker_wait(monkeypatch, target) -> None:
    monkeypatch.setenv("EINHERJAR_PLATFORM", "opencode")
    events = []

    @contextmanager
    def warming(enabled, observer):
        events.append(("start", enabled))
        try:
            yield
        finally:
            events.append(("stop", enabled))

    def run(request):
        events.append(("worker", request.model))
        return runner_ok(request)

    def read(ref):
        events.append(("context", ref))
        return ContextUsage(680_000, 1_000_000)

    monkeypatch.setattr("einherjar_cli.cli.warm_parent_during_wait", warming)
    monkeypatch.setattr("einherjar_cli.cli.read_context_usage", read)
    registry, out, err = FakeRegistry(), io.StringIO(), io.StringIO()
    options = dict(
        prompt="Review the API",
        model="openai/gpt-6.1-terra#high",
        warm_parent=True,
        settings=SETTINGS,
        registry=registry,
        project="proj",
        runner=run,
        out=out,
        err=err,
    )
    code = await (spawn(**options) if target is None else ask(target, **options))

    assert code == 0
    assert events == [
        ("start", True),
        ("worker", "openai/gpt-6.1-terra#high"),
        ("stop", True),
        ("context", registry.created[0]["session_ref"]),
    ]
    assert registry.updated == [("u-1", "completed", None)]
    assert "context:    680,000 / 1,000,000 tokens (68.0%);" in out.getvalue()
    assert "hello from the agent" in out.getvalue()


async def test_ask_records_spawns_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EINHERJAR_PLATFORM", "opencode")
    registry, out, err = FakeRegistry(), io.StringIO(), io.StringIO()

    code = await ask(
        "Backend Django",
        prompt="Review the API",
        theme="api review",
        settings=SETTINGS,
        registry=registry,
        project="proj",
        runner=runner_ok,
        out=out,
        err=err,
    )

    assert code == 0
    row = registry.created[0]
    assert row["session_ref"].startswith("ses_")
    assert row["domain"] == "backend-django"
    assert row["theme"] == "api review"
    assert registry.updated == [("u-1", "completed", None)]
    assert out.getvalue().startswith(row["session_ref"])
    assert "hello from the agent" in out.getvalue()


async def test_a_registry_outage_does_not_stop_the_consult(tmp_path: Path) -> None:
    registry, out, err = DownRegistry(), io.StringIO(), io.StringIO()
    buffer = PendingBuffer(tmp_path / "pending.jsonl")

    code = await ask(
        "Backend Django",
        prompt="Review the API",
        settings=SETTINGS,
        registry=registry,
        buffer=buffer,
        project="proj",
        runner=runner_ok,
        out=out,
        err=err,
    )

    assert code == 0
    records = buffer.read()
    assert records[0]["action"] == "create"
    assert records[0]["row"]["session_ref"] == out.getvalue().splitlines()[0]
    assert records[1]["action"] == "close"
    assert records[1]["status"] == "completed"
    assert "buffered" in err.getvalue()
    assert registry.updated == []


async def test_a_failed_turn_closes_its_row_as_failed() -> None:
    registry, out, err = FakeRegistry(), io.StringIO(), io.StringIO()

    code = await ask(
        "Backend Django",
        prompt="Review the API",
        settings=SETTINGS,
        registry=registry,
        project="proj",
        runner=runner_fail,
        out=out,
        err=err,
    )

    assert code == 1
    assert registry.updated == [("u-1", "failed", "awakening failed\n")]
    assert "awakening failed" in err.getvalue()
    assert err.getvalue().endswith("context:    unknown\n")


async def test_a_spawn_that_cannot_start_closes_its_row_failed() -> None:
    registry, out, err = FakeRegistry(), io.StringIO(), io.StringIO()

    code = await ask(
        "Backend Django",
        prompt="Review the API",
        settings=SETTINGS,
        registry=registry,
        project="proj",
        runner=runner_raises,
        out=out,
        err=err,
    )

    assert code == 1
    assert registry.updated[0][1] == "failed"
    assert "could not start" in err.getvalue()


async def test_wrap_up_closes_the_row() -> None:
    registry, out, err = FakeRegistry(), io.StringIO(), io.StringIO()
    seen: list[TurnRequest] = []

    def runner(request: TurnRequest) -> subprocess.CompletedProcess:
        seen.append(request)
        return runner_ok(request)

    code = await wrap_up(
        "ses_abc",
        settings=SETTINGS,
        registry=registry,
        project="proj",
        runner=runner,
        out=out,
        err=err,
    )

    assert code == 0
    assert seen[0].prompt == WRAP_PROMPT
    assert registry.created[0]["session_ref"] == "ses_abc"
    assert registry.updated == [("u-1", "completed", None)]


async def test_sessions_prints_the_rows() -> None:
    registry, out = FakeRegistry(), io.StringIO()
    registry.rows = [
        {
            "session_ref": "ses_1",
            "platform": "opencode",
            "status": "active",
            "theme": "api review",
            "machine": "m",
            "machine_label": "laptop",
        }
    ]

    code = await sessions(registry=registry, out=out)

    assert code == 0
    assert "ses_1" in out.getvalue() and "api review" in out.getvalue()


async def test_sessions_flushes_the_buffer_before_listing(tmp_path: Path) -> None:
    registry, out = FakeRegistry(), io.StringIO()
    buffer = PendingBuffer(tmp_path / "pending.jsonl")
    buffer.append(
        {
            "action": "create",
            "row": {"machine": "m", "session_ref": "ses_late", "platform": "opencode"},
        }
    )

    await sessions(registry=registry, buffer=buffer, out=out)

    assert registry.created[0]["session_ref"] == "ses_late"
    assert buffer.read() == []


async def test_a_buffered_close_replays_as_a_completed_row(tmp_path: Path) -> None:
    registry, out = FakeRegistry(), io.StringIO()
    buffer = PendingBuffer(tmp_path / "pending.jsonl")
    buffer.append(
        {
            "action": "close",
            "row": {"machine": "m", "session_ref": "ses_late", "platform": "opencode"},
            "status": "completed",
        }
    )

    await sessions(registry=registry, buffer=buffer, out=out)

    assert registry.created[0]["session_ref"] == "ses_late"
    assert registry.updated == [("u-1", "completed", None)]
    assert buffer.read() == []


async def test_a_foreground_turn_writes_its_log_and_prints_an_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One file, and the shape the caller reads: ref, metadata, then the answer."""
    monkeypatch.setenv("EINHERJAR_CONFIG_DIR", str(tmp_path))
    registry, out = FakeRegistry(), io.StringIO()

    code = await ask(
        "Backend Django",
        prompt="Review the API",
        theme="api review",
        settings=SETTINGS,
        registry=registry,
        project="proj",
        runner=runner_ok,
        out=out,
        err=io.StringIO(),
    )

    assert code == 0
    text = out.getvalue()
    ref = text.splitlines()[0]
    assert ref == registry.created[0]["session_ref"]

    log = tmp_path / "turns" / f"{ref}.out"
    assert log.read_text(encoding="utf-8") == "hello from the agent\n"

    metadata, answer = text.split("-" * 60, 1)
    assert "status:     completed" in metadata
    assert "platform:   claude" in metadata
    assert f"output:     {log}" in metadata
    assert "context:    unknown" in metadata
    assert "hello from the agent" not in metadata
    assert answer.lstrip("\n") == "hello from the agent\n"


async def test_a_second_turn_appends_to_the_same_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The log is every turn on that ref; the conclusion is only the last one."""
    monkeypatch.setenv("EINHERJAR_CONFIG_DIR", str(tmp_path))
    registry = FakeRegistry()
    ref = "ses_0123456789abcdef0123456789abcdef"

    for _ in range(2):
        await ask(
            ref,
            prompt="again",
            settings=SETTINGS,
            registry=registry,
            project="proj",
            runner=runner_ok,
            out=io.StringIO(),
            err=io.StringIO(),
        )

    log = tmp_path / "turns" / f"{ref}.out"
    assert log.read_text(encoding="utf-8") == "hello from the agent\n" * 2


async def test_a_new_opencode_session_is_created_before_it_is_printed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EINHERJAR_PLATFORM", "opencode")
    created: list[tuple] = []
    monkeypatch.setattr(
        "einherjar_cli.cli.create_session", lambda ref, **kwargs: created.append((ref, kwargs))
    )
    registry = FakeRegistry()

    await ask(
        "Backend Django",
        prompt="Review the API",
        theme="api review",
        settings=SETTINGS,
        registry=registry,
        project="proj",
        runner=runner_ok,
        out=io.StringIO(),
        err=io.StringIO(),
    )

    assert created == [
        (
            registry.created[0]["session_ref"],
            {"directory": os.getcwd(), "title": "api review"},
        )
    ]


async def test_a_resume_and_a_claude_turn_create_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resume must not create, and Claude's own ``--session-id`` already does."""
    created: list[str] = []
    monkeypatch.setattr("einherjar_cli.cli.create_session", lambda ref, **k: created.append(ref))

    await ask(
        "ses_abc",
        prompt="again",
        settings=SETTINGS,
        registry=FakeRegistry(),
        project="proj",
        runner=runner_ok,
        out=io.StringIO(),
        err=io.StringIO(),
    )
    await ask(
        "Backend Django",
        prompt="Review the API",
        settings=SETTINGS,
        registry=FakeRegistry(),
        project="proj",
        runner=runner_ok,
        out=io.StringIO(),
        err=io.StringIO(),
    )

    assert created == []


async def test_a_refused_create_closes_the_row_without_starting_a_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EINHERJAR_PLATFORM", "opencode")

    def refuse(ref: str, **kwargs) -> None:
        raise PlatformError("the platform would not create session")

    monkeypatch.setattr("einherjar_cli.cli.create_session", refuse)
    registry, err = FakeRegistry(), io.StringIO()
    ran: list[TurnRequest] = []

    code = await ask(
        "Backend Django",
        prompt="Review the API",
        settings=SETTINGS,
        registry=registry,
        project="proj",
        runner=ran.append,
        out=io.StringIO(),
        err=err,
    )

    assert code == 1
    assert ran == []
    assert registry.updated[0][1] == "failed"
    assert "could not start" in err.getvalue()


async def test_result_prefers_the_envelope_and_falls_back_to_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EINHERJAR_CONFIG_DIR", str(tmp_path))
    turns = tmp_path / "turns"
    turns.mkdir(parents=True)
    (turns / "ses_bg.result.md").write_text("envelope body\n", encoding="utf-8")
    (turns / "ses_bg.out").write_text("log body\n", encoding="utf-8")
    (turns / "ses_fg.out").write_text("foreground log\n", encoding="utf-8")

    out = io.StringIO()
    assert await result("ses_bg", out=out, err=io.StringIO()) == 0
    assert out.getvalue() == "envelope body\n"

    # A foreground ref has no envelope, and saying "no recorded output" would be false.
    out = io.StringIO()
    assert await result("ses_fg", out=out, err=io.StringIO()) == 0
    assert out.getvalue() == "foreground log\n"

    out = io.StringIO()
    assert await result("ses_bg", full=True, out=out, err=io.StringIO()) == 0
    assert out.getvalue() == "log body\n"

    err = io.StringIO()
    assert await result("ses_missing", out=io.StringIO(), err=err) == 1
    assert "no recorded output for ses_missing" in err.getvalue()


def test_reply_log_preserves_utf8_and_lf() -> None:
    path = append_reply("ses_bytes", "line one\ncafé\n")
    append_reply("ses_bytes", "line three\n")
    assert path.read_bytes() == "line one\ncafé\nline three\n".encode("utf-8")


@pytest.mark.parametrize("operation", ["ask", "wrap-up"])
@pytest.mark.parametrize(
    ("runner", "expected_code", "expected_status"),
    [(runner_ok, 0, "completed"), (runner_fail, 1, "failed"), (runner_raises, 1, "failed")],
)
async def test_close_outage_is_buffered_and_replayed(
    operation, runner, expected_code, expected_status, tmp_path: Path
) -> None:
    class CloseOutage(FakeRegistry):
        async def update_session(self, uuid, *, status, error=None):
            raise RegistryError("synthetic close outage")

    registry = CloseOutage()
    buffer = PendingBuffer(tmp_path / "pending.jsonl")
    options = dict(
        settings=SETTINGS,
        registry=registry,
        buffer=buffer,
        runner=runner,
        project="proj",
        out=io.StringIO(),
        err=io.StringIO(),
    )
    if operation == "ask":
        code = await ask("ses_close_outage", prompt="Task", **options)
    else:
        code = await wrap_up("ses_close_outage", **options)
    assert code == expected_code
    records = buffer.read()
    assert len(records) == 1
    assert records[0]["action"] == "close"
    assert records[0]["status"] == expected_status
    assert records[0]["row"]["session_ref"] == "ses_close_outage"
    assert (records[0]["error"] is not None) == (expected_status == "failed")
    recovered = FakeRegistry()
    await sessions(registry=recovered, buffer=buffer, out=io.StringIO())
    assert buffer.read() == []
    assert len(recovered.created) == 1
    assert recovered.updated == [("u-1", expected_status, records[0]["error"])]


async def test_wrap_up_requires_ref_without_recording_or_running(tmp_path: Path) -> None:
    registry, requests, err = FakeRegistry(), [], io.StringIO()
    code = await wrap_up(
        "software-architect",
        settings=SETTINGS,
        registry=registry,
        buffer=PendingBuffer(tmp_path / "pending.jsonl"),
        runner=requests.append,
        project="proj",
        out=io.StringIO(),
        err=err,
    )
    assert code == 1
    assert registry.created == registry.updated == requests == []
    assert "existing session ref" in err.getvalue()


async def test_wrap_up_flushes_pending_before_recording(tmp_path: Path) -> None:
    registry = FakeRegistry()
    buffer = PendingBuffer(tmp_path / "pending.jsonl")
    buffer.append(
        {
            "action": "close",
            "row": {
                "machine": "m",
                "session_ref": "ses_previous",
                "platform": "opencode",
            },
            "status": "completed",
        }
    )
    assert (
        await wrap_up(
            "ses_current",
            settings=SETTINGS,
            registry=registry,
            buffer=buffer,
            runner=runner_ok,
            project="proj",
            out=io.StringIO(),
            err=io.StringIO(),
        )
        == 0
    )
    assert [r["session_ref"] for r in registry.created] == ["ses_previous", "ses_current"]
    assert buffer.read() == []
