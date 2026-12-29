"""Worker definitions: a JSON file that starts a lean Claude Code turn instead of a full session.

The field names are Claude Code's own (the options of its Agent SDK), so its documentation explains
the values. Everything is checked here, before a session or a registry row exists, because Claude
Code ignores some mistakes silently and the worker would then run with more or less than was meant.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from einherjar_cli.state.paths import config_dir

_TOOL = re.compile(r"[A-Za-z]\w*")
#: ``Tool``, ``Tool(specifier)`` or ``mcp__server__tool``: one rule, never an option or a list.
_RULE = re.compile(r"[A-Za-z][\w*-]*(\(.+\))?", re.DOTALL)


class WorkerError(RuntimeError):
    """The definition, or the way it was used, was refused before anything started."""


@dataclass(frozen=True)
class WorkerDefinition:
    """What one worker may use. See the client README for every field."""

    tools: tuple[str, ...]
    allowed_tools: tuple[str, ...] = ()
    disallowed_tools: tuple[str, ...] = ()
    # Server entries can hold credentials, so they stay out of any printed representation.
    mcp_servers: dict[str, dict] = field(default_factory=dict, repr=False)
    system_prompt: str | None = None
    model: str | None = None
    effort: str | None = None


def _text(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise WorkerError(f"{name} must be a string")
    if not value.strip():
        raise WorkerError(f"{name} is blank: give it a value or leave it out")
    return value


def _strings(name: str, value: object, shape: re.Pattern[str], expected: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise WorkerError(f"{name} must be a list of strings")
    for index, item in enumerate(value):
        text = _text(f"{name}[{index}]", item)
        if not shape.fullmatch(text):
            raise WorkerError(f"{name}[{index}] is {text!r}: expected {expected}")
    return tuple(value)


def _tools(name: str, value: object) -> tuple[str, ...]:
    return _strings(name, value, _TOOL, "one tool name, such as Bash")


def _rules(name: str, value: object) -> tuple[str, ...]:
    return _strings(name, value, _RULE, "one permission rule, such as Bash(git status *)")


def _servers(name: str, value: object) -> dict[str, dict]:
    if not isinstance(value, dict):
        raise WorkerError(f"{name} must be an object of server name to server configuration")
    for server, config in value.items():
        if not server.strip():
            raise WorkerError(f"{name} has a blank server name")
        if not isinstance(config, dict) or not config:
            raise WorkerError(f"{name}.{server} must be a server configuration object")
    return value


#: The definition's field, the attribute it fills, and its check.
_FIELDS = {
    "tools": ("tools", _tools),
    "allowedTools": ("allowed_tools", _rules),
    "disallowedTools": ("disallowed_tools", _rules),
    "mcpServers": ("mcp_servers", _servers),
    "systemPrompt": ("system_prompt", _text),
    "model": ("model", _text),
    "effort": ("effort", _text),
}


def load_worker(path_text: str) -> WorkerDefinition:
    """Read and check a definition. Every refusal names the file and the field."""
    if not path_text.strip():
        raise WorkerError("--worker is blank: pass the path of a worker definition")
    try:
        # utf-8-sig: Windows PowerShell writes a byte order mark that JSON does not allow.
        body = json.loads(Path(path_text).read_text(encoding="utf-8-sig"))
    except OSError as exc:
        reason = exc.strerror or exc
        raise WorkerError(f"cannot read worker definition {path_text}: {reason}") from exc
    except ValueError as exc:
        raise WorkerError(f"worker definition {path_text} is not valid JSON: {exc}") from exc
    try:
        if not isinstance(body, dict):
            raise WorkerError("the file must hold one JSON object")
        unknown = [name for name in body if name not in _FIELDS]
        if unknown:
            raise WorkerError(
                f"unknown field {', '.join(map(repr, unknown))}; known fields: {', '.join(_FIELDS)}"
            )
        if "tools" not in body:
            raise WorkerError("tools is required: list the built-in tools, or [] for none")
        values = {}
        for name, value in body.items():
            attribute, check = _FIELDS[name]
            values[attribute] = check(name, value)
        return WorkerDefinition(**values)
    except WorkerError as exc:
        raise WorkerError(f"worker definition {path_text}: {exc}") from exc


def worker_options(worker: WorkerDefinition, files: Path) -> list[str]:
    """Claude Code's start options for a definition, whose files are in ``files``.

    ``--setting-sources ""`` keeps this machine's own settings from widening the permissions, and
    ``dontAsk`` refuses what no rule allows, since nobody is there to answer a question.
    """
    options = ["--setting-sources", "", "--strict-mcp-config", "--permission-mode", "dontAsk"]
    options += ["--tools", ",".join(worker.tools)]
    if worker.allowed_tools:
        options += ["--allowedTools", *worker.allowed_tools]
    if worker.disallowed_tools:
        options += ["--disallowedTools", *worker.disallowed_tools]
    if worker.mcp_servers:
        options += ["--mcp-config", str(files / "mcp.json")]
    if worker.system_prompt is not None:
        options += ["--system-prompt-file", str(files / "system-prompt.md")]
    return options


def write_worker_files(worker: WorkerDefinition, files: Path) -> None:
    """The parts that do not belong on a command line: long text, and possible credentials."""
    if worker.mcp_servers:
        (files / "mcp.json").write_text(
            json.dumps({"mcpServers": worker.mcp_servers}), encoding="utf-8"
        )
    if worker.system_prompt is not None:
        (files / "system-prompt.md").write_text(worker.system_prompt, encoding="utf-8", newline="")


# --- which sessions are workers ---------------------------------------------------------


def _record(ref: str) -> Path:
    return config_dir() / "workers" / ref.lower()


def remember_worker(ref: str, path_text: str) -> None:
    """Note, before the turn starts, that this Claude Code session runs from a definition."""
    record = _record(ref)
    try:
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(str(Path(path_text).resolve()) + "\n", encoding="utf-8", newline="\n")
    except OSError as exc:
        raise WorkerError(f"cannot record the worker session at {record}: {exc}") from exc


def definition_of(ref: str) -> str | None:
    """The definition that this session runs from, when it runs from one."""
    record = _record(ref)
    if not record.is_file():
        return None
    return record.read_text(encoding="utf-8", errors="replace").strip()


def refuse_plain_resume(ref: str) -> None:
    """Refuse to resume a worker without its definition.

    Claude Code applies start options to one process only, so a resume without them silently
    becomes a full session with every tool, connector and permission of this machine.
    """
    definition = definition_of(ref)
    if definition is None:
        return
    raise WorkerError(
        f"session {ref} runs from a worker definition, and resuming it without one would make it "
        f'a full session. Use: einherjar ask {ref} --worker "{definition}" --prompt "..."'
    )
