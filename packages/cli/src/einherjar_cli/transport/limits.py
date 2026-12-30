"""What an ordinary Claude Code worker may do without asking.

Files are free within its folder; another folder is asked for. Claude judges other steps itself (its
``auto`` mode), and the commands named here always ask, because they reach other people or cannot be
undone. The list catches the usual way to write a command, not
every way, so the worker is told the same in words. What has to be safe for certain must be out of a
worker's reach altogether.
"""

from __future__ import annotations

import json
from pathlib import Path

from einherjar_cli.keeper.claude import FILE_TOOLS

PROJECT_FILE = ".einherjar.json"

ASK_FIRST = (
    # push and publish
    "git push",
    "git push *",
    "git * push",
    "git * push *",
    "gh release *",
    "gh pr merge *",
    "gh workflow run *",
    "npm publish*",
    "pnpm publish*",
    "yarn publish*",
    "uv publish*",
    "twine upload *",
    "docker push *",
    # deploy and reach servers
    "kamal *",
    "kubectl *",
    "terraform apply*",
    "vercel*",
    "netlify deploy*",
    "aws *",
    "az *",
    "gcloud *",
    "ssh *",
    "scp *",
    # delete, or throw work away
    "rm *",
    "rmdir *",
    "del *",
    "Remove-Item *",
    "git reset --hard*",
    "git clean *",
    "git branch -D *",
    # databases
    "psql *",
    "mysql *",
    "sqlcmd *",
    "dropdb *",
    "dotnet ef database *",
)

INSTRUCTION = (
    "You are a worker started by another agent. Ask before anything that reaches other people or "
    "cannot be undone, such as push, deploy, publish, delete or a change to a database, however "
    "the command is written: just try it, and the question goes to whoever started you. When "
    "something is refused, do not look for another way to do it; go on without it and say so."
)

#: Of 145 questions that workers had asked, about half were for a long command with a variable or a
#: script in it, which Claude Code cannot check (2026-12-30).
_OWN_FOLDER = (
    " What you are asked to write belongs in your working folder, and a file name without a path "
    "means a file there. Only for helper files that nobody asked for, such as scratch scripts, "
    "logs and screenshots, use {temp} and not /tmp: TEMP and TMP point there, and you may read, "
    "write and edit in it without a question. Do not clean it up; it is removed for you. A command "
    "that cannot be checked before it runs always asks. So keep commands short, with full paths "
    "instead of variables, and write a longer script into a file in that folder with the Write "
    "tool and run the file. Never put into a script what has to be asked for; run that as a "
    "command of its own."
)

#: What awakening as an agent takes. It only reads.
AWAKENING_TOOLS = (
    "mcp__munnin__awaken",
    "mcp__munnin__get_memory",
    "mcp__munnin__read_procedure",
    "mcp__hermod__awaken_coder",
    "mcp__hermod__read_procedure",
)

#: What saving memories takes. Deleting, archiving and account tools are not here.
MEMORY_TOOLS = tuple(
    f"mcp__munnin__{name}"
    for name in (
        "read_procedure",
        "read_resource",
        "get_memory",
        "list_memories",
        "search_memories",
        "create_episode",
        "prepend_episode_entry",
        "insert_memory",
        "append_memory_body",
        "prepend_memory_body",
        "edit_memory_body",
        "multi_edit_memory_body",
        "edit_memory_metadata",
    )
)


#: What wrapping up a project takes on top: its notes and its map. Moving entries is not here.
PROJECT_TOOLS = tuple(
    f"mcp__hermod__{name}"
    for name in (
        "read_resource",
        "list_agent_context",
        "list_shared_context",
        "search_context",
        "grep_context",
        "create_agent_context_entry",
        "create_shared_context_entry",
        "read_map",
        "update_map",
    )
)


class LimitsError(RuntimeError):
    """The project's own list cannot be used."""


def ask_first(folder: Path) -> tuple[str, ...]:
    """The project's own list when it has one, else the usual one."""
    path = folder / PROJECT_FILE
    if not path.is_file():
        return ASK_FIRST
    try:
        body = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise LimitsError(f"cannot read {path}: {exc}") from exc
    commands = body.get("askFirst") if isinstance(body, dict) else None
    if not isinstance(commands, list) or not all(
        isinstance(command, str) and command.strip() for command in commands
    ):
        raise LimitsError(f'{path} must hold {{"askFirst": ["git push *", ...]}}')
    return tuple(commands)


def limit_options(folder: Path, *, may_save: bool, temp: Path) -> list[str]:
    """Claude Code's start options for a worker without a definition of its own.

    ``temp`` is its folder for temporary files, where files are free as well. As a setting it gives
    access to files only: skills and instructions in it are not loaded.
    """
    rules = [
        f"{tool}({command})" for command in ask_first(folder) for tool in ("Bash", "PowerShell")
    ]
    rules += FILE_TOOLS
    options = [
        "--permission-mode",
        "auto",
        "--settings",
        json.dumps({"permissions": {"ask": rules, "additionalDirectories": [str(temp)]}}),
        "--append-system-prompt",
        INSTRUCTION + _OWN_FOLDER.format(temp=temp),
    ]
    tools = AWAKENING_TOOLS + (MEMORY_TOOLS + PROJECT_TOOLS if may_save else ())
    return [*options, "--allowedTools", ",".join(dict.fromkeys(tools))]
