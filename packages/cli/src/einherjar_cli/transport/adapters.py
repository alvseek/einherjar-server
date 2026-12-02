"""The two transport arms, ported from the bash fleet with their argv asserted one for one.

A turn is a blocking child process in the project directory: prompt in, final text on stdout.
Parallel execution and completion notification belong to the invoking platform's task tool.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable, Literal, Mapping

Mode = Literal["new", "resume"]


class PlatformError(RuntimeError):
    """The platform refused something the client needs before it can start a turn."""


_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_OPENCODE_REF = re.compile(r"ses_[A-Za-z0-9_-]+")


@dataclass(frozen=True)
class TurnRequest:
    """One blocking turn, exactly as the platform needs it."""

    platform: str
    mode: Mode
    session_ref: str
    prompt: str
    model: str | None = None
    effort: str | None = None


def detect_platform(env: Mapping[str, str] | None = None) -> str:
    """The calling harness: an explicit override, OpenCode's markers, else Claude Code."""
    env = os.environ if env is None else env
    override = env.get("EINHERJAR_PLATFORM", "").strip()
    if override:
        return override
    if env.get("AI_AGENT") == "opencode" or env.get("OPENCODE") == "1":
        return "opencode"
    return "claude"


def platform_for_ref(ref: str) -> str | None:
    """Which platform owns a ref, by its own shape. ``None`` for something that is not a ref."""
    if _UUID.match(ref):
        return "claude"
    if ref.startswith("ses_"):
        return "opencode"
    return None


def is_opencode_session_ref(ref: str) -> bool:
    """Validate a ref before putting it in an OpenCode API request."""
    return _OPENCODE_REF.fullmatch(ref) is not None


def calling_opencode_session() -> str | None:
    """Read the calling harness's own ref, independently of worker platform overrides."""
    ref = os.environ.get("OPENCODE_SESSION_ID", "")
    in_opencode = os.environ.get("OPENCODE") == "1" or os.environ.get("AI_AGENT") == "opencode"
    if in_opencode and os.environ.get("CLAUDECODE") != "1" and is_opencode_session_ref(ref):
        return ref
    return None


#: What an OpenCode turn runs on when the caller names no model. A spawned run has no session to
#: inherit a model from, and OpenCode's own default is a free-tier alias that refuses to run outside
#: an OpenCode session, so the fleet's model is written here instead of left to the platform.
#: ``--model`` and ``EINHERJAR_MODEL_<ALIAS>`` still win.
OPENCODE_DEFAULT_MODEL = "opencode-go/deepseek-v4.1-flash"


def resolve_model(
    platform: str, model: str | None, env: Mapping[str, str] | None = None
) -> str | None:
    """A platform's model name, or ``None`` to let the platform default apply.

    Claude takes an alias directly, and its own default is a usable model, so naming none leaves the
    flag off. OpenCode takes ``provider/model``: a bare alias is looked up in
    ``EINHERJAR_MODEL_<ALIAS>`` rather than inventing a provider here. An unmapped alias is refused,
    and no model at all yields the fleet's own.
    """
    if model is None:
        return OPENCODE_DEFAULT_MODEL if platform == "opencode" else None
    if not model.strip():
        raise PlatformError("explicit model is blank: pass a model value or omit --model")
    if platform == "opencode" and "/" not in model:
        env = os.environ if env is None else env
        variable = "EINHERJAR_MODEL_" + model.upper().replace("-", "_")
        resolved = env.get(variable, "").strip()
        if not resolved or "/" not in resolved:
            raise PlatformError(
                f"cannot resolve explicit model {model!r}: set {variable} to provider/model "
                "or pass a qualified provider/model directly. "
                f"In PowerShell, use ${{env:{variable}}} = 'provider/model'."
            )
        return resolved
    return model


def resolve_effort(platform: str, effort: str | None) -> str | None:
    """Claude Code's effort level, or ``None`` when no level was asked for.

    The value travels through unchanged: Claude Code owns the vocabulary of levels, and a level it
    adds later keeps working without a list here going stale. A platform that cannot apply it is
    refused rather than quietly ignored, because a setting the caller believes took effect is worse
    than one it never could have set.
    """
    if effort is None:
        return None
    if not effort.strip():
        raise PlatformError("explicit effort is blank: pass a level or omit --effort")
    if platform != "claude":
        raise PlatformError(
            f"--effort applies to Claude Code targets only, and this target is {platform}. "
            "Omit --effort for an OpenCode worker, or choose a Claude Code target."
        )
    return effort


def argv_for(request: TurnRequest) -> list[str]:
    """The exact command line for one turn. This is the whole platform-specific surface."""
    if request.platform not in ("opencode", "claude"):
        raise ValueError(f"unknown platform {request.platform!r}: expected 'claude' or 'opencode'")
    effort = resolve_effort(request.platform, request.effort)
    if request.platform == "opencode":
        # --auto is what makes a non-interactive run possible: a permission prompt has nobody to
        # answer it, so anything not explicitly denied is approved.
        argv = ["opencode", "run", "--session", request.session_ref, "--auto"]
        if request.model:
            argv += ["--model", request.model]
        return argv + [request.prompt]

    if request.platform == "claude":
        argv = ["claude", "--print"]
        argv += (
            ["--session-id", request.session_ref]
            if request.mode == "new"
            else ["--resume", request.session_ref]
        )
        if request.model:
            argv += ["--model", request.model]
        if effort is not None:
            argv += ["--effort", effort]
        return argv + [request.prompt]


def resolve_command(argv: list[str]) -> list[str]:
    """The argv to execute, with the platform's real entry point in front.

    On Windows a CLI installed by npm is a `.cmd` shim, and CreateProcess cannot start one directly,
    so it has to go through ``cmd.exe /c``. ``which`` finds it; passing the bare name does not.
    """
    found = shutil.which(argv[0])
    if found is None:
        return argv
    lowered = found.lower()
    if os.name == "nt" and lowered.endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/c", found, *argv[1:]]
    if os.name == "nt" and lowered.endswith(".ps1"):
        return ["powershell", "-NoProfile", "-File", found, *argv[1:]]
    return [found, *argv[1:]]


def run_turn(
    request: TurnRequest,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> subprocess.CompletedProcess:
    """Run the turn and return the completed process.

    stdout carries the reply and stderr the platform's progress lines.
    """
    return runner(resolve_command(argv_for(request)), capture_output=True, text=True)


def create_session(
    ref: str,
    *,
    directory: str | None = None,
    title: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    """Create the session the client is about to print, so the ref names one that exists.

    ``opencode run --session`` creates an unknown id only on newer releases, so a client that
    prints the ref before the turn cannot depend on that. Asking the platform directly makes the
    ref real on every version, and failing here is better than failing after it has been shown.

    The directory travels with the request because a session created without one belongs to the
    caller's home project, and a turn resumed from a project directory would then run against it.
    """
    body: dict[str, object] = {"id": ref, "location": {"directory": directory or os.getcwd()}}
    if title:
        body["title"] = title
    argv = ["opencode", "api", "post", "/api/session", "--data", json.dumps(body)]
    result = runner(resolve_command(argv), capture_output=True, text=True)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-500:]
        raise PlatformError(f"the platform would not create session {ref}: {detail}")
