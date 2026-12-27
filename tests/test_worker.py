"""Worker definitions: what is refused, the exact start options, and what reaches the process."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from einherjar_cli.cli import _main, ask, build_parser, spawn, wrap_up
from einherjar_cli.state.pending import PendingBuffer
from einherjar_cli.transport.adapters import (
    PlatformError,
    TurnRequest,
    argv_for,
    resolve_worker_command,
    run_turn,
)
from einherjar_cli.transport.worker import WorkerDefinition, WorkerError, load_worker
from tests.test_cli import SETTINGS, FakeRegistry

UUID = "3f8a2b1c-9d4e-4f7a-8e2b-5c6d9a1b4e7f"
FULL = {
    "tools": ["Bash", "Read"],
    "allowedTools": ["Bash(git status *)", 'Bash(python -c "print(1, 2)")', "mcp__notes__read"],
    "disallowedTools": ["Bash(ls *)"],
    "mcpServers": {"notes": {"command": "notes-server", "args": ["--quiet"]}},
    "systemPrompt": "Do one thing.\nReport it.",
    "model": "claude-sonnet-5-6",
    "effort": "low",
}


def define(folder: Path, body: object) -> str:
    path = folder / "worker.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return str(path)


# --- the definition -------------------------------------------------------------------


def test_every_field_is_read(tmp_path: Path) -> None:
    assert load_worker(define(tmp_path, FULL)) == WorkerDefinition(
        tools=("Bash", "Read"),
        allowed_tools=tuple(FULL["allowedTools"]),
        disallowed_tools=("Bash(ls *)",),
        mcp_servers=FULL["mcpServers"],
        system_prompt="Do one thing.\nReport it.",
        model="claude-sonnet-5-6",
        effort="low",
    )


def test_a_byte_order_mark_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "worker.json"
    path.write_text('{"tools": []}', encoding="utf-8-sig")
    assert load_worker(str(path)) == WorkerDefinition(tools=())


def test_connector_configuration_is_not_printed() -> None:
    worker = WorkerDefinition(tools=(), mcp_servers={"x": {"env": {"KEY": "hidden-value"}}})
    assert "hidden-value" not in repr(TurnRequest("claude", "new", UUID, "hi", worker=worker))


@pytest.mark.parametrize(
    "body,named",
    [
        ({"tools": [], "allowed_tools": []}, "allowed_tools"),
        ({"tools": [], "permissionMode": "bypassPermissions"}, "permissionMode"),
        ({}, "tools is required"),
        ([], "one JSON object"),
        ({"tools": "Bash"}, "tools must be a list"),
        ({"tools": None}, "tools must be a list"),
        ({"tools": [1]}, r"tools\[0\] must be a string"),
        ({"tools": ["Bash", " "]}, r"tools\[1\] is blank"),
        ({"tools": ["Bash,Read"]}, r"tools\[0\]"),
        ({"tools": ["Bash(git *)"]}, r"tools\[0\]"),
        ({"tools": [], "allowedTools": "Bash"}, "allowedTools must be a list"),
        ({"tools": [], "allowedTools": [""]}, r"allowedTools\[0\] is blank"),
        ({"tools": [], "allowedTools": ["--dangerously-skip-permissions"]}, r"allowedTools\[0\]"),
        ({"tools": [], "allowedTools": ["git status"]}, r"allowedTools\[0\]"),
        ({"tools": [], "disallowedTools": ["Bash()"]}, r"disallowedTools\[0\]"),
        ({"tools": [], "mcpServers": ["notes"]}, "mcpServers must be an object"),
        ({"tools": [], "mcpServers": {"notes": "x"}}, "mcpServers.notes"),
        ({"tools": [], "mcpServers": {" ": {"command": "x"}}}, "mcpServers has a blank"),
        ({"tools": [], "systemPrompt": "\n"}, "systemPrompt is blank"),
        ({"tools": [], "systemPrompt": None}, "systemPrompt must be a string"),
        ({"tools": [], "model": ""}, "model is blank"),
        ({"tools": [], "effort": 3}, "effort must be a string"),
    ],
)
@pytest.mark.parametrize("command", ["spawn", "ask"])
async def test_a_bad_definition_is_refused_before_anything_exists(
    command: str, body: object, named: str, tmp_path: Path
) -> None:
    path = define(tmp_path, body)
    with pytest.raises(WorkerError, match=named) as refused:
        load_worker(path)
    assert path in str(refused.value)
    await _refused(command, path, str(refused.value), tmp_path)


async def test_a_file_that_cannot_be_used_is_refused_by_name(tmp_path: Path) -> None:
    missing, broken = str(tmp_path / "missing.json"), tmp_path / "broken.json"
    broken.write_text("{tools", encoding="utf-8")
    await _refused("spawn", missing, missing, tmp_path)
    await _refused("spawn", str(broken), "not valid JSON", tmp_path)
    await _refused("spawn", " ", "--worker is blank", tmp_path)


async def _run(command: str, tmp_path: Path, runner, **options) -> tuple[int, FakeRegistry, str]:
    registry, err = FakeRegistry(), io.StringIO()
    common = dict(
        prompt="Task",
        settings=SETTINGS,
        registry=registry,
        runner=runner,
        project="proj",
        out=io.StringIO(),
        err=err,
        buffer=PendingBuffer(tmp_path / "pending.jsonl"),
    )
    target = options.pop("target", UUID)
    call = spawn(**common, **options) if command == "spawn" else ask(target, **common, **options)
    return await call, registry, err.getvalue()


def _forbidden(request: TurnRequest) -> subprocess.CompletedProcess:
    raise AssertionError("a refused definition must not start a turn")


async def _refused(command: str, path: str, message: str, tmp_path: Path, **options) -> None:
    code, registry, err = await _run(command, tmp_path, _forbidden, worker=path, **options)
    assert code == 1
    assert message in err
    assert registry.created == registry.updated == []
    assert not (tmp_path / "config" / "workers").exists()


async def test_other_targets_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = define(tmp_path, {"tools": []})
    await _refused("ask", path, "not an agent name", tmp_path, target="Backend Django")
    await _refused("ask", path, "this target is opencode", tmp_path, target="ses_abc")
    monkeypatch.setenv("EINHERJAR_PLATFORM", "opencode")
    await _refused("spawn", path, "--worker applies to Claude Code", tmp_path)
    with pytest.raises(PlatformError, match="--worker"):
        argv_for(
            TurnRequest("opencode", "new", "ses_abc", "hi", worker=WorkerDefinition(())), tmp_path
        )


# --- the start options ----------------------------------------------------------------


@pytest.mark.parametrize("mode,flag", [("new", "--session-id"), ("resume", "--resume")])
def test_the_exact_start_options(mode: str, flag: str, tmp_path: Path) -> None:
    worker = load_worker(define(tmp_path, FULL))
    request = TurnRequest("claude", mode, UUID, "hello", worker.model, worker.effort, worker)
    assert argv_for(request, tmp_path) == [
        "claude",
        "--print",
        flag,
        UUID,
        "--model",
        "claude-sonnet-5-6",
        "--effort",
        "low",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--permission-mode",
        "dontAsk",
        "--tools",
        "Bash,Read",
        "--allowedTools",
        "Bash(git status *)",
        'Bash(python -c "print(1, 2)")',
        "mcp__notes__read",
        "--disallowedTools",
        "Bash(ls *)",
        "--mcp-config",
        str(tmp_path / "mcp.json"),
        "--system-prompt-file",
        str(tmp_path / "system-prompt.md"),
    ]


def test_the_smallest_definition_has_no_tools_and_no_connectors(tmp_path: Path) -> None:
    request = TurnRequest("claude", "new", UUID, "hello", worker=WorkerDefinition(tools=()))
    assert argv_for(request, tmp_path) == [
        "claude",
        "--print",
        "--session-id",
        UUID,
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--permission-mode",
        "dontAsk",
        "--tools",
        "",
    ]


@pytest.mark.parametrize("command", ["spawn", "ask"])
@pytest.mark.parametrize(
    "explicit,expected",
    [
        ({}, ("claude-sonnet-5-6", "low")),
        ({"model": "opus"}, ("opus", "low")),
        ({"effort": "high"}, ("claude-sonnet-5-6", "high")),
    ],
)
async def test_an_explicit_model_or_effort_wins(
    command: str, explicit: dict, expected: tuple, tmp_path: Path
) -> None:
    seen: list[TurnRequest] = []

    def runner(request: TurnRequest) -> subprocess.CompletedProcess:
        seen.append(request)
        return subprocess.CompletedProcess([], 0, stdout="done", stderr="")

    path = define(tmp_path, FULL)
    code, registry, _ = await _run(command, tmp_path, runner, worker=path, **explicit)
    assert code == 0
    assert registry.updated == [("u-1", "completed", None)]
    assert (seen[0].model, seen[0].effort) == expected
    assert seen[0].worker == load_worker(path)
    assert seen[0].prompt == "Task"


@pytest.mark.parametrize("command", [["spawn"], ["ask", UUID]])
async def test_the_command_line_passes_the_file(
    command: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict] = []

    async def record(*args, **kwargs) -> int:
        seen.append(kwargs)
        return 0

    monkeypatch.setattr(f"einherjar_cli.cli.{command[0]}", record)
    parser = build_parser()
    await _main(parser.parse_args([*command, "--prompt", "Task", "--worker", "w.json"]))
    await _main(parser.parse_args([*command, "--prompt", "Task"]))
    assert [call["worker"] for call in seen] == ["w.json", None]


# --- resuming -------------------------------------------------------------------------


async def test_a_worker_session_cannot_be_resumed_without_a_definition(tmp_path: Path) -> None:
    path = define(tmp_path, FULL)

    def fails(request: TurnRequest) -> subprocess.CompletedProcess:
        raise OSError("interrupted")

    # Even a turn that failed leaves a session behind, so it is recorded before it starts.
    assert (await _run("ask", tmp_path, fails, worker=path))[0] == 1

    for ref in (UUID, UUID.upper()):
        code, registry, err = await _run("ask", tmp_path, _forbidden, target=ref)
        assert code == 1
        assert registry.created == []
        assert "--worker" in err and str(Path(path).resolve()) in err

    registry, err = FakeRegistry(), io.StringIO()
    assert (
        await wrap_up(UUID, settings=SETTINGS, registry=registry, runner=_forbidden, err=err) == 1
    )
    assert registry.created == []
    assert "--worker" in err.getvalue()


async def test_a_spawned_worker_is_recorded_under_its_ref(tmp_path: Path) -> None:
    seen: list[TurnRequest] = []

    def runner(request: TurnRequest) -> subprocess.CompletedProcess:
        seen.append(request)
        return subprocess.CompletedProcess([], 0, stdout="done", stderr="")

    await _run("spawn", tmp_path, runner, worker=define(tmp_path, FULL))
    ref = seen[0].session_ref
    assert (await _run("ask", tmp_path, _forbidden, target=ref))[0] == 1


async def test_an_ordinary_session_still_resumes_plainly(tmp_path: Path) -> None:
    seen: list[TurnRequest] = []

    def runner(request: TurnRequest) -> subprocess.CompletedProcess:
        seen.append(request)
        return subprocess.CompletedProcess([], 0, stdout="done", stderr="")

    assert (await _run("ask", tmp_path, runner))[0] == 0
    assert seen[0].worker is None
    assert argv_for(seen[0]) == ["claude", "--print", "--resume", UUID, "Task"]


# --- what reaches the process ---------------------------------------------------------

RECORDER = """
import json, pathlib, sys
args = sys.argv[1:]
read = lambda flag: pathlib.Path(args[args.index(flag) + 1]).read_bytes().decode("utf-8")
print(json.dumps({
    "args": args,
    "prompt": sys.stdin.buffer.read().decode("utf-8"),
    "system": read("--system-prompt-file"),
    "mcp": json.loads(read("--mcp-config")),
}))
sys.stdout.flush()
sys.stdout.buffer.write("caf\\u00e9 \\u2713".encode("utf-8"))
"""


def test_long_and_awkward_text_arrives_whole(tmp_path: Path) -> None:
    """Through a real child process: past every Windows limit, with everything cmd.exe rewrites."""
    awkward = 'line "one"\n%PATH% ^ & | < > !x! \\"\\\\ \u2713 caf\u00e9\n'
    system, prompt = awkward * 5000, awkward * 2000
    rule = 'Bash(python -c "print(\'%PATH% & ^ | \\\\\')" *)'
    worker = WorkerDefinition(
        tools=("Bash",),
        allowed_tools=(rule,),
        mcp_servers={"notes": {"command": "x", "env": {"TEXT": awkward}}},
        system_prompt=system,
    )
    script = tmp_path / "recorder.py"
    script.write_text(RECORDER, encoding="utf-8")
    folders: list[Path] = []

    def runner(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
        folders.append(Path(argv[argv.index("--mcp-config") + 1]).parent)
        return subprocess.run([sys.executable, str(script), *argv[1:]], **kwargs)

    result = run_turn(TurnRequest("claude", "new", UUID, prompt, worker=worker), runner=runner)

    assert result.returncode == 0, result.stderr
    first, last = result.stdout.splitlines()
    got = json.loads(first)
    # Compared outside the assertion: pytest takes minutes to describe a difference this long.
    whole = {"system": got["system"] == system, "prompt": got["prompt"] == prompt}
    assert whole == {"system": True, "prompt": True}
    assert len(system) > 200_000 and len(prompt) > 80_000
    assert got["args"][got["args"].index("--allowedTools") + 1] == rule
    assert got["args"][got["args"].index("--setting-sources") + 1] == ""
    assert got["mcp"] == {"mcpServers": worker.mcp_servers}
    assert last == "caf\u00e9 \u2713"
    assert not folders[0].exists()


@pytest.mark.skipif(sys.platform != "win32", reason="npm installs a batch shim on Windows only")
def test_a_worker_never_runs_through_a_batch_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "claude.cmd").write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(PlatformError, match="native executable"):
        resolve_worker_command(["claude", "--print"])

    native = tmp_path / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"")
    assert resolve_worker_command(["claude", "--print"]) == [str(native), "--print"]
