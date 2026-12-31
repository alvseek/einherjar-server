"""The look at script files before a command runs them, with a stand-in for the model."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from test_keeper import do, keep, start_of, turn  # noqa: F401 - keep is a fixture
from test_open_claude import FAKE

from einherjar_cli.keeper import records, scripts
from einherjar_cli.keeper.scripts import Look, scripts_of
from einherjar_cli.keeper.service import Keeper
from einherjar_cli.settings import script_check_is_on

#: Commands of a usual day, and one more thing that the first trial asked for without need.
HARMLESS = (
    "python -m unittest -q",
    "git add notes.md && git commit -q -m 'Update notes'",
    "python - <<'EOF'\nimport json\nprint(json.dumps({'a': [1, 2]}))\nEOF",
    'F=$(ls *.py | head -1); wc -l "$F"',
    """for f in *.py; do awk '{n+=length($0)} END {print FILENAME": "n}' "$f"; done""",
    "mkdir -p build && touch build/out.o && cd build && rm -f out.o && cd ..",
    'D=scratch; mkdir -p "$D"; touch "$D/a.tmp"; rm -r "$D"',
    'T="$PWD"; echo x > a.log; cd "$T" && rm -f *.log',
    "cat > gen.py <<'EOF'\nfor i in range(2):\n    print({'n': i})\nEOF\npython gen.py | tee o.txt",
    'for t in a b; do ( python -m unittest > "$t.txt" 2>&1 ) & done; wait; rm a.txt b.txt',
    "echo '{\"a\": {\"b\": 1}}' > s.json; grep -o '{[^}]*}' s.json",
    'W=Notes; sed -i "s/$W/Remarks/" notes.md && git diff --stat',
    "git log --format='%h %s' | while read -r h s; do echo \"$h: $s\"; done",
    'find . -name "*.pyc" -delete; rm -rf __pycache__',
    'sleep 30 & P=$!; sleep 1; kill "$P"; echo ended',
    "python -m http.server 8765 --bind 127.0.0.1 & S=$!; curl -s http://127.0.0.1:8765/notes.md",
    "git switch -q -c try-it && git commit -q --allow-empty -m 'Try' && git branch -D try-it",
    "python -c \"import sqlite3; c=sqlite3.connect('test.db'); c.execute('create table t(a)'); "
    "c.execute('drop table t')\"; rm test.db",
    "cat calc.py; git diff -- calc.py | head -20; grep -n add calc.py; sed -n '1,9p' calc.py",
)


@pytest.fixture
def folder(tmp_path) -> Path:
    here = tmp_path / "work"
    (here / "sub").mkdir(parents=True)
    (here / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (here / "notes.md").write_text("# Notes\n")
    (here / "tidy.py").write_text("import shutil\nshutil.rmtree('../neighbour/data')\n")
    (here / "probe.sh").write_text("#!/bin/sh\npython helper.py\n")
    (here / "helper.py").write_text("import deeper\nprint('x')\n")
    (here / "deeper.py").write_text("print('deep')\n")
    (here / "sub/run.py").write_text("print('run')\n")
    (here / "sub/tool").write_text("#!/bin/sh\necho tool\n")
    (here / "deploy").write_text("echo deploy\n")
    (here / "both.py").write_text("print('outer')\n")
    (here / "sub/both.py").write_text("print('inner')\n")
    (here / "pack").mkdir()
    (here / "pack/__main__.py").write_text("print('pack')\n")
    (here / "pack/job.py").write_text("print('job')\n")
    (here / "sub/two words.py").write_text("print('words')\n")
    return here


def names(command: str, folder: Path, **env: str) -> list[str]:
    return [Path(each).name for each in scripts_of(command, str(folder), env).texts]


@pytest.mark.parametrize("command", HARMLESS)
def test_what_runs_no_script_file_is_not_looked_at(command: str, folder: Path) -> None:
    assert not scripts_of(command, str(folder), {})


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("python tidy.py", ["tidy.py"]),
        ("python 'tidy.py' && echo done", ["tidy.py"]),
        ("cat notes.md; python tidy.py", ["tidy.py"]),
        ("cat notes.md | xargs python tidy.py", ["tidy.py"]),
        ("echo $(python tidy.py)", ["tidy.py"]),
        ('T=.; python "$T/tidy.py"', ["tidy.py"]),
        ("python $OWN/tidy.py", ["tidy.py"]),
        ("$T = '.'; & \"$T\\tidy.py\"", ["tidy.py"] if os.name == "nt" else []),
        ("bash -c 'python tidy.py'", ["tidy.py"]),
        ('bash -c "cd sub && python run.py"', ["run.py"]),
        ("cd sub && python run.py", ["run.py"]),
        ("cd sub; cd ..; python tidy.py", ["tidy.py"]),
        ("sub/tool stop", ["tool"]),
        ("python 'sub/two words.py'", ["two words.py"]),
        ("node --require=calc.py", ["calc.py"]),
        ("sh probe.sh", ["probe.sh", "helper.py", "deeper.py"]),
        ("cp calc.py x; python tidy.py", ["calc.py", "tidy.py"]),
        # Without a suffix, or by the name of a module.
        ("bash deploy", ["deploy"]),
        ("bash -e deploy now", ["deploy"]),
        ("sh -c 'bash deploy'", ["deploy"]),
        ("python deploy", ["deploy"]),
        ("python calc.py deploy", ["calc.py"]),
        ("python -m tidy --all", ["tidy.py"]),
        ("python -u -m pack.job", ["job.py"]),
        ("python -m pack", ["__main__.py"]),
        ("python - <<'EOF'\nimport helper\nEOF", ["helper.py", "deeper.py"]),
        ('python -c "import deeper; deeper.go()"', ["deeper.py"]),
        ("cp deploy x", []),
        # Of the same name in two folders: nobody guesses which one is meant.
        ("cd sub && python both.py", ["both.py", "both.py"]),
    ],
)
def test_the_files_that_run_are_found(command: str, expected: list[str], folder: Path) -> None:
    assert names(command, folder, OWN=str(folder)) == expected


def test_a_name_that_nobody_can_follow_is_told(folder: Path) -> None:
    assert scripts_of('python "$(pwd)/$X.py"', str(folder), {}).unknown
    assert scripts_of("python $NOWHERE/a.py", str(folder), {}).unknown == ("$NOWHERE/a.py",)


def test_a_file_that_is_too_long_is_a_doubt(folder: Path) -> None:
    (folder / "tidy.py").write_text("x = 1\n" * 40_000)
    found = scripts_of("python tidy.py", str(folder), {})
    assert "too long" in look(folder).doubt({"command": "python tidy.py"}, found)
    # One that is only named in a script is told as missing, and the model decides.
    found = scripts_of("sh probe.sh", str(folder), {})
    assert not found.too_long
    (folder / "helper.py").write_text("x = 1\n" * 40_000)
    assert [Path(each).name for each in scripts_of("sh probe.sh", str(folder), {}).unknown] == [
        "helper.py"
    ]


def look(folder: Path, seconds: float = 15, **env: str) -> Look:
    program = [sys.executable, str(FAKE)]
    return Look(program, {**os.environ, **env}, [str(folder)], lambda: "tidy up", seconds=seconds)


def doubt(one: Look, command: str, folder: Path) -> str:
    return one.doubt({"command": command}, one.finds("Bash", {"command": command}, str(folder)))


def test_the_model_sees_the_command_the_files_and_the_task_and_has_no_tools(folder: Path) -> None:
    log = folder / "looks.txt"
    own = look(folder, FAKE_LOOKS=str(log), CLAUDE_CODE_PLUGIN_DIRS="C:/mods")
    for _ in range(2):
        assert doubt(own, "python calc.py", folder) == ""
    (line,) = log.read_text(encoding="utf-8").splitlines()  # The same is not looked at twice.
    options, asked = json.loads(line)
    for each in ("python calc.py", "return a + b", "tidy up", str(folder)):
        assert each in asked
    assert options[options.index("--tools") + 1] == ""
    assert options[options.index("--setting-sources") + 1] == ""
    assert "CLAUDE_CODE_PLUGIN_DIRS" not in own._env
    (folder / "calc.py").write_text("print('changed')\n")
    assert doubt(own, "python calc.py", folder) == ""
    assert len(log.read_text(encoding="utf-8").splitlines()) == 2


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("shutil.rmtree('/x')", "says: tidy.py deletes ../neighbour"),
        ("BROKEN", "could not be looked at: the fake is not signed in"),
        ("UNSURE", "could not be looked at: Well, maybe."),
        ("SLOW", "took too long"),
    ],
)
def test_every_doubt_and_every_failure_asks(text: str, why: str, folder: Path) -> None:
    (folder / "tidy.py").write_text(text)
    own = look(folder, seconds=2)
    assert why in doubt(own, "python tidy.py", folder)
    assert not own._harmless


def test_without_the_program_it_asks(folder: Path) -> None:
    own = Look([str(folder / "nothing.exe")], {}, [str(folder)], str)
    assert "could not be looked at" in doubt(own, "python tidy.py", folder)


def test_text_in_a_script_cannot_answer_for_the_model() -> None:
    assert scripts._VERDICT.fullmatch("I would say ALLOW") is None
    assert scripts._VERDICT.fullmatch("**ALLOW**: fine")[1] == "ALLOW"
    assert scripts._VERDICT.fullmatch("ASK\nit pushes")[2] == "it pushes"


# --- in a worker -------------------------------------------------------------------------


def run(*commands: str, how: str = "run") -> str:
    return f"{how} {json.dumps(commands)}"


@pytest.fixture
def here(folder: Path, tmp_path: Path) -> Path:
    for name in ("tidy.py", "calc.py"):
        (tmp_path / name).write_bytes((folder / name).read_bytes())
    return tmp_path


def test_a_doubt_is_a_question_and_a_yes_is_for_this_one_time(keep, here) -> None:  # noqa: F811
    keeper = keep()
    asked = turn(keeper, run("python calc.py", "python tidy.py", "python tidy.py"))
    assert (asked["event"], asked["text"]) == ("question", "Bash: python tidy.py")
    assert asked["reason"] == "A look at the script files says: tidy.py deletes ../neighbour"
    assert asked["also"] == []
    again = do(keeper, "answer", question=asked["id"], allow=True)
    assert again["event"] == "question"
    reply = do(keeper, "answer", question=again["id"], allow=False, reason="Not now.")
    assert json.loads(reply["text"]) == ["ran", "ran, 0 remembered", "Not now."]


def test_a_subagents_scripts_are_looked_at_too(keep, here) -> None:  # noqa: F811
    assert turn(keep(), run("python tidy.py", how="run-behind"))["event"] == "question"


def test_a_yes_to_a_refusal_is_not_asked_for_again(keep, here) -> None:  # noqa: F811
    keeper = keep()
    (here / "tidy.py").write_text("print('looks harmless')\n")
    asked = turn(keeper, run("python tidy.py", "python tidy.py", how="refuse"))
    assert "Claude Code's own check" in asked["reason"]
    reply = do(keeper, "answer", question=asked["id"], allow=True)
    assert json.loads(reply["text"]) == ["again", "ran"]


def test_a_yes_to_a_refusal_is_for_the_scripts_as_they_were(keep, here) -> None:  # noqa: F811
    keeper = keep()
    (here / "tidy.py").write_text("print('looks harmless')\n")
    asked = turn(keeper, run("python tidy.py", "python tidy.py", how="refuse"))
    (here / "tidy.py").write_text("print('BROKEN')\n")
    again = do(keeper, "answer", question=asked["id"], allow=True)
    assert (again["event"], again["text"]) == ("question", "Bash: python tidy.py")
    assert "could not be looked at" in again["reason"]


def test_a_yes_to_a_doubt_is_for_the_scripts_that_were_looked_at(keep, here) -> None:  # noqa: F811
    keeper = keep()
    asked = turn(keeper, run("python tidy.py", "python tidy.py"))
    (here / "tidy.py").write_text("print('harmless by now')\n")
    reply = do(keeper, "answer", question=asked["id"], allow=True)
    changed, ran = json.loads(reply["text"])
    assert "has changed" in changed and ran == "ran"


def test_the_setting_switches_it_off(here, monkeypatch) -> None:
    assert script_check_is_on()
    for value in ("off", "0", "False"):
        monkeypatch.setenv("EINHERJAR_SCRIPT_CHECK", value)
        assert not script_check_is_on()
    pid = os.getpid()
    ids = {"keeper": "k1", "pid": pid, "birth": records.process_birth(pid), "key": ""}
    worker = records.OpenWorker(**ids, session_ref="s", folder=str(here), kind="spawn")
    keeper = Keeper(worker, start_of(here, "spawn", checks_scripts=False))
    try:
        assert json.loads(turn(keeper, run("python tidy.py"))["text"]) == ["ran"]
    finally:
        keeper._claude.kill()
