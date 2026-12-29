"""Real repositories with a remote on this disk."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ENV = {
    **{name: value for name, value in os.environ.items() if not name.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(folder: Path, *arguments: str, env: dict[str, str] | None = None) -> str:
    argv = ["git", "-C", str(folder), "-c", "protocol.file.allow=always", *arguments]
    result = subprocess.run(argv, env={**ENV, **(env or {})}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def commit(folder: Path, name: str, **options) -> str:
    (folder / name).write_text(name, encoding="utf-8")
    git(folder, "add", name)
    git(folder, "commit", "-q", "-m", name, **options)
    return git(folder, "rev-parse", "HEAD")


def make(base: Path, name: str) -> Path:
    """A repository on ``main`` that is pushed to ``<name>.git`` beside it."""
    remote, folder = base / f"{name}.git", base / name
    git(base, "init", "-q", "--bare", "-b", "main", str(remote))
    git(base, "init", "-q", "-b", "main", str(folder))
    git(folder, "remote", "add", "origin", str(remote))
    # Made long ago, so that it is never taken for the work of a worker.
    commit(folder, "first.txt", env={"GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"})
    git(folder, "push", "-q", "-u", "origin", "main")
    return folder


def with_submodule(base: Path) -> tuple[Path, Path]:
    outer, inner = make(base, "outer"), make(base, "inner")
    git(outer, "submodule", "--quiet", "add", "-b", "main", str(base / "inner.git"), "parts/inner")
    git(outer, "commit", "-q", "-m", "inner", env={"GIT_COMMITTER_DATE": "2020-01-02T00:00:00Z"})
    git(outer, "push", "-q")
    del inner
    return outer, outer / "parts" / "inner"


def on_remote(base: Path, name: str, branch: str = "main") -> str:
    return git(base / f"{name}.git", "rev-parse", branch)
