"""The Git repositories in a worker's folder: what is not pushed, and which push is its own.

Only reads. The scope is the repository the folder belongs to and the submodules inside it, never
the one around it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from einherjar_cli.keeper.job import start_options

SHELL_TOOLS = ("Bash", "PowerShell")

_SECONDS = 20
#: One command, a full path, and nothing that a shell would interpret.
_PUSH = re.compile(r"""git +-C +("[^"]+"|'[^']+'|[^\s"'\\]+) +push((?: +[\w./-]+)*)(?: +2>&1)?""")
_INTERPRETED = re.compile(r"[;&|<>$`(){}\[\]*?!%^#~\r\n]")
_HARMLESS = {"-u", "--set-upstream", "-v", "--verbose", "-q", "--quiet", "--porcelain"}
#: Settings that make a plain push send more than the current branch, or force it.
_SETTINGS = r"^(push\.(default|followtags|recursesubmodules)|remote\..*\.(push|mirror))$"
_USUAL = {
    "push.default": {"simple", "current"},
    "push.followtags": {"false"},
    "push.recursesubmodules": {"no", "check"},
}


class Repositories:
    def __init__(self, folder: str, env: Mapping[str, str]) -> None:
        self._env = {**env, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
        self._program = shutil.which("git", path=env.get("PATH") or env.get("Path"))
        top = self._git(folder, "rev-parse", "--show-toplevel")
        #: The outermost first.
        self.roots: list[Path] = self._with_submodules(Path(top)) if top else []

    def unpushed(self, since: float) -> str:
        """Commits made since then that no remote has, in words. Nothing to push to counts not."""

        def look(root: Path) -> str:
            if not self._git(root, "remote"):
                return ""
            range_ = ("HEAD", "--not", "--remotes")
            count = self._git(root, "rev-list", "--count", f"--max-age={int(since)}", *range_)
            if count is None:
                return "its commits could not be read"
            return _count(int(count), "commit") + " not pushed" if int(count) else ""

        return self._in_words(look)

    def left(self) -> str:
        """Everything that is not committed or not pushed, whoever made it, in words."""

        def look(root: Path) -> str:
            changes = self._git(root, "status", "--porcelain", "--ignore-submodules=dirty")
            if changes is None:
                return "its changes could not be read"
            found = [_count(len(changes.splitlines()), "changed file")] if changes else []
            if self._git(root, "remote"):
                count = self._git(root, "rev-list", "--count", "HEAD", "--not", "--remotes")
                if count and int(count):
                    found.append(_count(int(count), "commit") + " not pushed")
            return ", ".join(found)

        return self._in_words(look)

    def is_own_push(self, command: str) -> bool:
        """Whether this pushes the current branch of one of these repositories, and nothing else.

        What is not certain is no: the caller is asked then.
        """
        match = _PUSH.fullmatch(command.strip())
        if match is None or _INTERPRETED.search(command.strip().removesuffix("2>&1")):
            return False
        path = native(match[1].strip("\"'"))
        root = next((each for each in self.roots if _is_same(each, path)), None)
        if root is None or not self._pushes_one_branch(root):
            return False
        words = match[2].split()
        if not all(word in _HARMLESS for word in words if word.startswith("-")):
            return False
        named = [word for word in words if not word.startswith("-")]
        branch = self._git(root, "symbolic-ref", "--short", "HEAD")
        remotes = (self._git(root, "remote") or "").splitlines()
        return (
            bool(branch)
            and len(named) <= 2
            and all(remote in remotes for remote in named[:1])
            and all(ref in (branch, "HEAD") for ref in named[1:])
        )

    def _pushes_one_branch(self, root: Path) -> bool:
        # Exit code 1, so None: none of these is set.
        lines = self._git(root, "config", "--get-regexp", _SETTINGS) or ""
        for line in lines.splitlines():
            name, _, value = line.partition(" ")
            if value.lower() not in _USUAL.get(name.lower(), ()):
                return False
        return True

    def _with_submodules(self, root: Path) -> list[Path]:
        found = [root]
        for entry in (self._git(root, "ls-files", "--stage", "-z") or "").split("\0"):
            if entry.startswith("160000 "):
                inner = root / entry.partition("\t")[2]
                if (inner / ".git").exists():
                    found += self._with_submodules(inner)
        return found

    def _in_words(self, look: Callable[[Path], str]) -> str:
        if not self.roots:
            return ""
        with ThreadPoolExecutor(8) as pool:
            found = zip(self.roots, pool.map(look, self.roots), strict=True)
            return "; ".join(f"{self._name(root)}: {text}" for root, text in found if text)

    def _name(self, root: Path) -> str:
        top = self.roots[0]
        return top.name if root == top else root.relative_to(top).as_posix()

    def _git(self, folder: Path | str, *arguments: str) -> str | None:
        """What Git says, or ``None`` when it fails."""
        if self._program is None:
            return None
        try:
            result = subprocess.run(
                [self._program, "-C", str(folder), *arguments],
                env=self._env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_SECONDS,
                **start_options(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode:
            return None
        return result.stdout.decode("utf-8", errors="replace").rstrip("\r\n")


def is_held(path: Path, env: Mapping[str, str]) -> bool:
    """Whether Git has this file as it is now, so that nothing is lost with it. In doubt, no."""
    program = shutil.which("git", path=env.get("PATH") or env.get("Path"))
    look = ["status", "--porcelain", "--ignored", "--untracked-files=all", "--", path.name]
    if program is None:
        return False
    try:
        result = subprocess.run(
            [program, "--literal-pathspecs", "-C", str(path.parent), *look],
            env={**env, "GIT_OPTIONAL_LOCKS": "0"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_SECONDS,
            **start_options(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and not result.stdout.strip()


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


def native(path: str) -> Path:
    """The path as this system writes it. Git Bash writes ``C:/x`` as ``/c/x`` too."""
    drive = re.fullmatch(r"/([a-zA-Z])(/.*)", path) if os.name == "nt" else None
    return Path(f"{drive[1]}:{drive[2]}" if drive else path)


def _is_same(root: Path, path: Path) -> bool:
    # A relative path depends on where the shell stands, which nobody here knows.
    return path.is_absolute() and os.path.normcase(root.resolve()) == os.path.normcase(
        path.resolve()
    )
