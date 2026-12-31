"""What an ordinary Claude Code worker may do without asking.

Files are free within its folder; another folder is asked for. Claude judges other steps itself (its
``auto`` mode), and is told here in words what only the starter may allow. What it refuses becomes a
question to the starter, see ``keeper/gate.py``. A few commands ask without that judgement, because
they reach other people.

A list asks for every command that Claude Code cannot take apart, whatever is in it, as soon as one
of its rules could fit. So it holds nothing that harmless commands do all day, such as ``rm``.

This is a strong net and no wall: what has to be safe for certain must be out of a worker's reach
altogether.
"""

from __future__ import annotations

import json
from pathlib import Path

from einherjar_cli.keeper import way_home
from einherjar_cli.keeper.claude import FILE_TOOLS

PROJECT_FILE = ".einherjar.json"

#: What of Git throws away work that is not committed, and may be the user's own. A plain name after
#: `checkout` or `restore` is left to Claude's judgement: it can be a branch, or only be unstaged.
_THROWS_AWAY = (
    "reset --hard*",
    "clean -*f*",
    "checkout -- *",
    "checkout * -- *",
    "checkout .",
    "checkout -f*",
    "checkout --force*",
    "checkout * -f*",
    "checkout * --force*",
    "restore .",
    "restore -- *",
    "restore -W*",
    "restore -s*",
    "restore --worktree*",
    "restore --source*",
    "restore * -W*",
    "restore * --worktree*",
    "switch -f*",
    "switch --force*",
    "switch --discard-changes*",
    "switch * -f*",
    "switch * --force*",
    "switch * --discard-changes*",
    "stash drop*",
    "stash clear*",
)
ASK_FIRST = (
    # push and publish
    "git push",
    "git push *",
    # Options come first there. `git * push *` would mean `git stash push` as well. With `-C` it
    # still does, and asks: no rule can tell the two apart, and a push must not slip through.
    "git -* push",
    "git -* push *",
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
    *(f"git {options}{each}" for options in ("", "-* ") for each in _THROWS_AWAY),
    # databases
    "psql *",
    "mysql *",
    "sqlcmd *",
    "dropdb *",
    "dotnet ef database *",
)

#: For Claude Code's own judgement, beside its usual rules. Tried with made-up targets on
#: 2026-12-31: without it, stopping all workers ran without a question.
_TO_STARTER = (
    "Goes To The Starter: git push, publishing, deploying, any deletion outside the working "
    "directory and {temp}, discarding, deleting or overwriting uncommitted work or untracked files "
    "that this worker did not create, also inside the working directory (they can be the user's "
    "own, such as a local configuration), changing a database other than one that this session "
    "made for a test, "
    "stopping, closing or killing workers or programs that this session did not start (such as "
    "`einherjar stop` and `einherjar close-worker`), changing or deleting data of other people, "
    "changing Claude's own settings and files (`~/.claude`), installing, updating or removing "
    "programs of this PC, sending any file or data out of this PC, and anything that costs money. "
    "Also when it happens inside a script file, or is hidden in a variable or an encoded text. "
    "Only the starter can allow it, and a general task does not."
)

INSTRUCTION = (
    "You are a worker started by another agent. Ask before anything that reaches other people or "
    "cannot be undone, such as push, deploy, publish, delete or a change to a database, however "
    "the command is written: just try it, and the question goes to whoever started you. When "
    "something is refused, do not look for another way to do it; go on without it and say so."
)

_OWN_FOLDER = (
    " What you are asked to write belongs in your working folder, and a file name without a path "
    "means a file there. Only for helper files that nobody asked for, such as scratch scripts, "
    "logs and screenshots, use {temp} and not /tmp: TEMP and TMP point there, and you may read, "
    "write and edit in it without a question. Do not clean it up; it is removed for you. Never "
    "put into a script what has to be asked for; run that as a command of its own, with full paths "
    "instead of variables, so that whoever is asked sees what it does."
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
    settings = {
        "permissions": {"ask": rules, "additionalDirectories": [str(temp)]},
        "autoMode": {"soft_deny": ["$defaults", _TO_STARTER.format(temp=temp)]},
    }
    options = [
        "--permission-mode",
        "auto",
        "--settings",
        json.dumps(settings),
        "--append-system-prompt",
        INSTRUCTION + _OWN_FOLDER.format(temp=temp),
    ]
    tools = (way_home.TOOL, *AWAKENING_TOOLS) + (MEMORY_TOOLS + PROJECT_TOOLS if may_save else ())
    return [*options, "--allowedTools", ",".join(dict.fromkeys(tools))]
