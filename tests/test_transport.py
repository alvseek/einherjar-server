"""The two arms, asserted one argv at a time — the same cases the bash suite pinned."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from einherjar_cli.keeper import way_home
from einherjar_cli.keeper.claude import FILE_TOOLS, OPEN_OPTIONS
from einherjar_cli.transport.adapters import (
    OPENCODE_DEFAULT_MODEL,
    PlatformError,
    TurnRequest,
    argv_for,
    create_session,
    detect_platform,
    open_argv,
    platform_for_ref,
    resolve_effort,
    resolve_model,
    run_turn,
)
from einherjar_cli.transport.limits import ASK_FIRST, LimitsError

UUID = "3f8a2b1c-9d4e-4f7a-8e2b-5c6d9a1b4e7f"


def opened(request: TurnRequest, tmp_path: Path) -> list[str]:
    """The options after those that keep Claude open, up to the worker's limits."""
    argv = open_argv(request, tmp_path, tmp_path)
    assert argv[: len(OPEN_OPTIONS) + 1] == ["claude", *OPEN_OPTIONS]
    assert "--dangerously-skip-permissions" not in argv
    assert request.prompt not in argv
    own = argv[len(OPEN_OPTIONS) + 1 : argv.index("--permission-mode")]
    # The tool that brings the user back is offered to each of them.
    assert own[-2:] == list(way_home.OPTIONS)
    return own[:-2]


def test_claude_new_uses_session_id(tmp_path: Path) -> None:
    request = TurnRequest("claude", "new", UUID, "hello", "sonnet")
    assert opened(request, tmp_path) == ["--session-id", UUID, "--model", "sonnet"]


def test_claude_resume_uses_resume(tmp_path: Path) -> None:
    assert opened(TurnRequest("claude", "resume", UUID, "hello"), tmp_path) == ["--resume", UUID]


@pytest.mark.parametrize("kind,may_save", [("ask", True), ("spawn", False), ("shared", False)])
def test_the_limits_of_an_ordinary_worker(kind: str, may_save: bool, tmp_path: Path) -> None:
    argv = open_argv(TurnRequest("claude", "new", UUID, "hello", kind=kind), tmp_path, tmp_path)
    limits = argv[argv.index("--permission-mode") :]
    assert limits[:2] == ["--permission-mode", "auto"]
    rules = json.loads(limits[limits.index("--settings") + 1])["permissions"]["ask"]
    for rule in ("Bash(git push *)", "PowerShell(git push *)", "Bash(git -* push *)"):
        assert rule in rules
    allowed = limits[limits.index("--allowedTools") + 1].split(",")
    assert "mcp__munnin__awaken" in allowed
    assert ("mcp__munnin__create_episode" in allowed) == may_save
    assert not [tool for tool in allowed if "delete" in tool or "archive" in tool]


def _matches(rule: str, command: str) -> bool:
    """As Claude Code reads a rule: a star is any text, and ` *` at the end may be missing."""
    pattern = re.escape(rule).replace(r"\*", ".*")
    return bool(re.fullmatch(re.sub(r"\\ \.\*$", "( .*)?", pattern), command, re.S))


@pytest.mark.parametrize(
    "command,asks",
    [
        ("git reset --hard", True),
        ("git reset --hard HEAD~1", True),
        ("git -C ../app reset --hard", True),
        ("git clean -f", True),
        ("git clean -fdx", True),
        ("git clean -d -f", True),
        ("git checkout -- local.json", True),
        ("git checkout HEAD -- .", True),
        ("git checkout .", True),
        ("git restore .", True),
        ("git restore -- a.txt", True),
        ("git restore --staged --worktree a.txt", True),
        ("git restore --source HEAD~1 a.txt", True),
        ("git -C ../app restore .", True),
        ("git -C ../app checkout .", True),
        ("git -C ../app checkout -f main", True),
        ("git checkout main -f", True),
        ("git switch -f main", True),
        ("git switch main --force", True),
        ("git switch --discard-changes main", True),
        ("git -C ../app switch --discard-changes main", True),
        ("git stash drop", True),
        ("git stash drop stash@{1}", True),
        ("git -C ../app stash clear", True),
        ("git -C ../app push origin main", True),
        ("git stash push -u -m tests", False),
        ("git stash push", False),
        ("git stash pop", False),
        ("git reset -q", False),
        ("git restore --staged a.txt", False),
        ("git -C ../app restore --staged .", False),
        ("git switch my-feature", False),
        ("git switch -c new-feature", False),
        ("git clean -n", False),
        ("git checkout -b new", False),
        ("git checkout main", False),
        ("git status", False),
        ("rm build.log", False),
    ],
)
def test_the_rules_stop_git_from_throwing_work_away(command: str, asks: bool) -> None:
    assert any(_matches(rule, command) for rule in ASK_FIRST) == asks


def test_what_only_the_starter_allows_is_said_in_words_and_not_by_rules_for_deleting(
    tmp_path: Path,
) -> None:
    argv = open_argv(TurnRequest("claude", "new", UUID, "hello"), tmp_path, tmp_path)
    settings = json.loads(argv[argv.index("--settings") + 1])
    rules = settings["permissions"]["ask"]
    # With a rule for `rm`, Claude Code asks for any command that it cannot take apart.
    assert "Bash(git push *)" in rules
    assert not [rule for rule in rules if rule.startswith(("Bash(rm", "PowerShell(Remove"))]
    usual, words = settings["autoMode"]["soft_deny"]
    assert usual == "$defaults"
    (own,) = settings["permissions"]["additionalDirectories"]
    for each in (
        "git push",
        "uncommitted work",
        "untracked files",
        "database",
        "einherjar stop",
        "~/.claude",
        "costs money",
        own,
    ):
        assert each in words


def test_a_project_can_have_its_own_list(tmp_path: Path) -> None:
    (tmp_path / ".einherjar.json").write_text('{"askFirst": ["make deploy"]}', encoding="utf-8")
    argv = open_argv(TurnRequest("claude", "new", UUID, "hello"), tmp_path, tmp_path)
    rules = json.loads(argv[argv.index("--settings") + 1])["permissions"]["ask"]
    assert rules == ["Bash(make deploy)", "PowerShell(make deploy)", *FILE_TOOLS]


@pytest.mark.parametrize("text", ["{", "[]", '{"askFirst": "git push"}', '{"askFirst": [""]}'])
def test_a_list_that_cannot_be_used_is_refused(text: str, tmp_path: Path) -> None:
    (tmp_path / ".einherjar.json").write_text(text, encoding="utf-8")
    with pytest.raises(LimitsError, match="einherjar.json"):
        open_argv(TurnRequest("claude", "new", UUID, "hello"), tmp_path, tmp_path)


def test_opencode_new_and_resume_are_the_same_call() -> None:
    new = argv_for(TurnRequest("opencode", "new", "ses_abc", "hello"))
    resume = argv_for(TurnRequest("opencode", "resume", "ses_abc", "hello"))
    assert new == ["opencode", "run", "--session", "ses_abc", "--auto", "hello"]
    assert new == resume


def test_opencode_model_is_passed_when_provider_qualified() -> None:
    argv = argv_for(
        TurnRequest("opencode", "new", "ses_abc", "hello", "commandcode/claude-sonnet-5-5")
    )
    assert argv[argv.index("--model") + 1] == "commandcode/claude-sonnet-5-5"


def test_an_unknown_platform_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown platform"):
        argv_for(TurnRequest("cursor", "new", "x", "hello"))


def test_detection_prefers_the_override_then_opencode_then_claude() -> None:
    assert detect_platform({"EINHERJAR_PLATFORM": "opencode", "AI_AGENT": ""}) == "opencode"
    assert detect_platform({"AI_AGENT": "opencode"}) == "opencode"
    assert detect_platform({"OPENCODE": "1"}) == "opencode"
    assert detect_platform({}) == "claude"


def test_a_ref_names_its_platform() -> None:
    assert platform_for_ref(UUID) == "claude"
    assert platform_for_ref("ses_abc123") == "opencode"
    assert platform_for_ref("Backend Django") is None


def test_model_resolution_is_per_platform() -> None:
    assert resolve_model("claude", "sonnet", {}) == "sonnet"
    assert resolve_model("opencode", "commandcode/x", {}) == "commandcode/x"
    env = {"EINHERJAR_MODEL_SONNET": "commandcode/claude-sonnet-5-5"}
    assert resolve_model("opencode", "sonnet", env) == "commandcode/claude-sonnet-5-5"


@pytest.mark.parametrize("mapping", [None, "", " ", "unqualified"])
def test_explicit_unresolved_model_is_refused(mapping: str | None) -> None:
    env = {} if mapping is None else {"EINHERJAR_MODEL_SONNET": mapping}
    with pytest.raises(PlatformError, match="EINHERJAR_MODEL_SONNET"):
        resolve_model("opencode", "sonnet", env)


def test_dotted_alias_preserves_key_and_explains_powershell() -> None:
    alias = "deepseek-v4.1-flash"
    key = "EINHERJAR_MODEL_DEEPSEEK_V4.1_FLASH"
    assert resolve_model("opencode", alias, {key: "opencode-go/deepseek-v4.1-flash"}) == (
        "opencode-go/deepseek-v4.1-flash"
    )
    with pytest.raises(PlatformError) as exc:
        resolve_model("opencode", alias, {})
    assert "${env:" + key + "}" in str(exc.value)


@pytest.mark.parametrize("platform", ["opencode", "claude"])
@pytest.mark.parametrize("model", ["", " ", "\t"])
def test_explicit_blank_model_does_not_default(platform: str, model: str) -> None:
    with pytest.raises(PlatformError, match="blank"):
        resolve_model(platform, model, {})


def test_opencode_names_the_fleet_model_when_none_is_given() -> None:
    """A spawned run inherits nothing, so the model has to be stated rather than defaulted.

    OpenCode's own default is a free-tier alias that refuses to run outside an OpenCode session,
    which made every consult fail at the first spawn until the model was passed by hand.
    """
    assert resolve_model("opencode", None, {}) == OPENCODE_DEFAULT_MODEL

    argv = argv_for(
        TurnRequest("opencode", "new", "ses_abc", "hello", model=resolve_model("opencode", None))
    )
    assert argv[argv.index("--model") + 1] == OPENCODE_DEFAULT_MODEL


def test_claude_keeps_its_own_default_model(tmp_path: Path) -> None:
    assert resolve_model("claude", None, {}) is None
    assert "--model" not in opened(TurnRequest("claude", "new", UUID, "hello"), tmp_path)


def test_claude_carries_an_effort_level(tmp_path: Path) -> None:
    """Effort rides beside the model: a target keeps its default model and still asks for more."""
    new = opened(TurnRequest("claude", "new", UUID, "hello", "sonnet", "high"), tmp_path)
    assert new == ["--session-id", UUID, "--model", "sonnet", "--effort", "high"]
    resumed = opened(TurnRequest("claude", "resume", UUID, "hello", effort="xhigh"), tmp_path)
    assert resumed == ["--resume", UUID, "--effort", "xhigh"]


def test_no_effort_leaves_the_claude_command_unchanged(tmp_path: Path) -> None:
    assert resolve_effort("claude", None) is None
    request = TurnRequest("claude", "new", UUID, "hello", "sonnet")
    assert "--effort" not in open_argv(request, tmp_path, tmp_path)


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max", "a-level-from-later"])
def test_effort_passes_through_unnamed_by_the_client(level: str) -> None:
    """The client carries no list of levels, so one Claude Code adds later still works."""
    assert resolve_effort("claude", level) == level


def test_effort_is_refused_on_a_target_that_cannot_apply_it() -> None:
    with pytest.raises(PlatformError, match="--effort"):
        resolve_effort("opencode", "high")
    with pytest.raises(PlatformError, match="--effort"):
        argv_for(TurnRequest("opencode", "new", "ses_abc", "hello", effort="high"))
    plain = argv_for(TurnRequest("opencode", "new", "ses_abc", "hello"))
    assert "--effort" not in plain


@pytest.mark.parametrize("level", ["", " ", "\t"])
def test_explicit_blank_effort_is_refused_like_a_blank_model(level: str) -> None:
    """Blank is an absent value, not a level, so it fails here rather than in the platform."""
    with pytest.raises(PlatformError, match="blank"):
        resolve_effort("claude", level)


def test_an_unknown_platform_is_refused_before_effort_is_resolved() -> None:
    with pytest.raises(ValueError, match="unknown platform"):
        argv_for(TurnRequest("cursor", "new", "x", "hello", effort="high"))


def test_run_turn_captures_the_reply() -> None:
    seen: dict = {}

    def runner(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, stdout="reply\n", stderr="progress\n")

    result = run_turn(TurnRequest("opencode", "new", "ses_abc", "hello"), runner=runner)

    assert result.stdout == "reply\n"
    assert "--session" in seen["argv"]
    assert seen["kwargs"] == {"capture_output": True, "text": True}


def test_a_windows_shim_is_run_through_the_command_interpreter(tmp_path) -> None:
    import os
    import sys

    from einherjar_cli.transport.adapters import resolve_command

    shim = tmp_path / "opencode.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")

    resolved = resolve_command([str(shim), "--version"])

    if sys.platform == "win32":
        assert resolved[0] == os.environ.get("COMSPEC", "cmd.exe")
        assert resolved[1] == "/c"
        assert resolved[2] == str(shim)
    else:
        # Outside Windows a .cmd is just a file, and the resolver leaves it alone.
        assert resolved[0] == str(shim)


def _capture(run_result: subprocess.CompletedProcess):
    seen: dict = {}

    def runner(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return run_result

    return seen, runner


def test_create_session_asks_the_platform_for_the_minted_id() -> None:
    """The ref has to exist before it is printed, and the directory is what places it."""
    seen, runner = _capture(subprocess.CompletedProcess([], 0, stdout='{"data":{}}', stderr=""))

    create_session("ses_abc", directory="C:/work/proj", title="api review", runner=runner)

    argv = seen["argv"]
    assert ["api", "post", "/api/session"] == argv[argv.index("api") :][:3]
    body = json.loads(argv[argv.index("--data") + 1])
    assert body == {
        "id": "ses_abc",
        "title": "api review",
        "location": {"directory": "C:/work/proj"},
    }
    assert seen["kwargs"] == {"capture_output": True, "text": True}


def test_create_session_omits_an_absent_title() -> None:
    seen, runner = _capture(subprocess.CompletedProcess([], 0, stdout="{}", stderr=""))

    create_session("ses_abc", directory="/tmp", runner=runner)

    body = json.loads(seen["argv"][seen["argv"].index("--data") + 1])
    assert "title" not in body
    assert body["location"] == {"directory": "/tmp"}


def test_create_session_fails_loudly_when_the_platform_refuses() -> None:
    """A ref that is not real must never reach a caller, so this raises instead of warning."""
    _, runner = _capture(
        subprocess.CompletedProcess([], 1, stdout="", stderr="Error: Session not found")
    )

    with pytest.raises(PlatformError, match="would not create session ses_abc"):
        create_session("ses_abc", directory="/tmp", runner=runner)
