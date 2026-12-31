"""What the keeper reads from Git, and which push passes without a question."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from git_repositories import ENV, commit, git, make, with_submodule

from einherjar_cli.keeper.repository import Repositories, is_held


def look(folder: Path) -> Repositories:
    return Repositories(str(folder), ENV)


def test_a_folder_without_a_repository(tmp_path) -> None:
    found = look(tmp_path)
    assert (found.roots, found.left(), found.unpushed(0)) == ([], "", "")
    assert not found.is_own_push(f'git -C "{tmp_path.as_posix()}" push')


def test_without_git_there_is_no_repository(tmp_path) -> None:
    make(tmp_path, "app")
    assert Repositories(str(tmp_path / "app"), {"PATH": str(tmp_path)}).roots == []


def test_what_is_left_and_what_is_not_pushed(tmp_path) -> None:
    app = make(tmp_path, "app")
    (app / "src").mkdir()
    assert look(app).left() == ""
    commit(app, "old.txt", env={"GIT_COMMITTER_DATE": "2021-01-01T00:00:00Z"})
    began = time.time() - 5
    assert look(app / "src").unpushed(began) == ""  # It was there before the worker.
    commit(app, "new.txt")
    (app / "open.txt").write_text("x", encoding="utf-8")
    assert look(app / "src").unpushed(began) == "app: 1 commit not pushed"
    assert look(app).left() == "app: 1 changed file, 2 commits not pushed"
    git(app, "push", "-q")
    assert look(app).unpushed(began) == ""
    assert look(app).left() == "app: 1 changed file"


def test_git_holds_a_file_only_as_it_was_committed(tmp_path) -> None:
    app = make(tmp_path, "app")
    held, odd = app / "first.txt", app / "[a].txt"
    assert is_held(held, ENV)
    assert not is_held(held, {"PATH": str(tmp_path)})  # Without Git nobody knows.
    held.write_text("his change", encoding="utf-8")
    assert not is_held(held, ENV)
    git(app, "add", "first.txt")
    assert not is_held(held, ENV)
    commit(app, "a.txt")
    odd.write_text("his", encoding="utf-8")
    assert not is_held(odd, ENV)  # The name is no pattern that finds a.txt.
    (app / ".gitignore").write_text("local.json", encoding="utf-8")
    (app / "local.json").write_text("{}", encoding="utf-8")
    assert not is_held(app / "local.json", ENV)
    (tmp_path / "plain.txt").write_text("x", encoding="utf-8")
    assert not is_held(tmp_path / "plain.txt", ENV)


def test_a_repository_without_a_remote_has_nothing_to_push(tmp_path) -> None:
    app = tmp_path / "app"
    git(tmp_path, "init", "-q", "-b", "main", str(app))
    commit(app, "a.txt")
    assert look(app).unpushed(0) == look(app).left() == ""


def test_submodules_are_in_scope_and_the_repository_around_is_not(tmp_path) -> None:
    outer, inner = with_submodule(tmp_path)
    assert [root.name for root in look(outer).roots] == ["outer", "inner"]
    assert [root.name for root in look(inner).roots] == ["inner"]
    commit(inner, "new.txt")
    (inner / "open.txt").write_text("x", encoding="utf-8")
    left = look(outer).left()
    # The outer one has a new pointer to commit; the open file belongs to the inner one only.
    assert left == "outer: 1 changed file; parts/inner: 1 changed file, 1 commit not pushed"
    assert look(outer).unpushed(time.time() - 5) == "parts/inner: 1 commit not pushed"
    assert look(outer).is_own_push(f'git -C "{inner.as_posix()}" push origin main')
    assert not look(inner).is_own_push(f'git -C "{outer.as_posix()}" push origin main')


@pytest.mark.parametrize(
    "arguments,passes",
    [
        ("push", True),
        ("push origin", True),
        ("push origin main", True),
        ("push origin HEAD", True),
        ("push -u origin main", True),
        ("push origin main 2>&1", True),
        ("push --force origin main", False),
        ("push -f", False),
        ("push --force-with-lease", False),
        ("push origin +main", False),
        ("push origin :main", False),
        ("push origin main:release", False),
        ("push origin HEAD:release", False),
        ("push origin other", False),
        ("push origin main other", False),
        ("push --delete origin main", False),
        ("push --tags", False),
        ("push --all", False),
        ("push --mirror", False),
        ("push --no-verify", False),
        ("push --receive-pack=x origin main", False),
        ("push elsewhere main", False),
        ("push ../other.git main", False),
        ("push https://example.com/x.git main", False),
        ("push && kamal deploy", False),
        ("push; ssh host", False),
        ("push | tee x", False),
        ("push > x", False),
        ("push\nkamal deploy", False),
        ("push $(x)", False),
        ("push origin main 2>&1 2>&1", False),
        ("reset --hard", False),
    ],
)
def test_only_a_plain_push_of_the_current_branch_passes(tmp_path, arguments, passes) -> None:
    app = make(tmp_path, "app")
    git(app, "branch", "other")
    assert look(app).is_own_push(f'git -C "{app.as_posix()}" {arguments}') is passes


def test_the_repository_has_to_be_named_in_full(tmp_path, monkeypatch) -> None:
    app = make(tmp_path, "app")
    make(tmp_path, "neighbour")
    monkeypatch.chdir(app)
    found = look(app)
    path = app.as_posix()
    if os.name == "nt":
        assert found.is_own_push(f"git -C '{app}' push")
        assert found.is_own_push(f'git -C "/{path[0].lower()}{path[2:]}" push')
    for command in (
        "git push",
        "git -C . push",
        f'git -C "{(tmp_path / "neighbour").as_posix()}" push',
        f'cd "{path}" && git push',
        f'git -c push.default=matching -C "{path}" push',
        f'GIT_SSH_COMMAND=x git -C "{path}" push',
        f'sudo git -C "{path}" push',
    ):
        assert not found.is_own_push(command), command


@pytest.mark.parametrize(
    "name,value",
    [
        ("push.default", "matching"),
        ("push.default", "upstream"),
        ("push.followTags", "true"),
        ("push.recurseSubmodules", "on-demand"),
        ("remote.origin.push", "+refs/heads/*:refs/heads/*"),
        ("remote.origin.mirror", "true"),
    ],
)
def test_settings_that_make_a_push_do_more_lead_to_a_question(tmp_path, name, value) -> None:
    app = make(tmp_path, "app")
    git(app, "config", name, value)
    assert not look(app).is_own_push(f'git -C "{app.as_posix()}" push')


def test_without_a_current_branch_it_is_a_question(tmp_path) -> None:
    app = make(tmp_path, "app")
    git(app, "checkout", "-q", "--detach")
    for arguments in ("push", "push origin HEAD", "push origin HEAD:main"):
        assert not look(app).is_own_push(f'git -C "{app.as_posix()}" {arguments}')
