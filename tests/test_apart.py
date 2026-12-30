"""No test can reach the real Einherjar, shown with a made-up one that a second pytest takes for it.

The user folders of that second pytest are a folder with one open worker. It is a
stand-in that only notes what it is asked.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from einherjar_cli.keeper import link, records

KEEPER = "apart0stand0in"
MADE_UP = ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME")
WAYS = {
    "the clean-up after a changed variable": """
def test_it(monkeypatch):
    monkeypatch.setenv("EINHERJAR_CONFIG_DIR", str(paths.default_config_dir()))
""",
    "the clean-up without the variable": """
def test_it(monkeypatch):
    monkeypatch.delenv("EINHERJAR_CONFIG_DIR")
""",
    "stop --all": """
def test_it(monkeypatch):
    monkeypatch.delenv("EINHERJAR_CONFIG_DIR")
    commands.run(build_parser().parse_args(["stop", "--all"]))
""",
    "a message to its keeper": f"""
def test_it():
    link.call("{KEEPER}", "key", {{"do": "stop"}})
""",
    "the clean-up of its folder by name": """
def test_it():
    apart.end_workers(paths.default_config_dir())
""",
    "the connectors of voice": """
def test_it(monkeypatch):
    monkeypatch.delenv("JORO_VOICE_CONNECTORS")
    voice.announce()
""",
    "the variable put away for the whole run": """
def test_it():
    import os
    del os.environ["EINHERJAR_CONFIG_DIR"]
""",
}
HEAD = """
import apart
from einherjar_cli.cli import build_parser
from einherjar_cli.install import voice
from einherjar_cli.keeper import commands, link
from einherjar_cli.state import paths
"""


@pytest.fixture
def made_up(tmp_path: Path):
    """The folder that the second pytest takes for the real one, and what its worker was asked."""
    asked: list[str] = []

    def handle(request: dict):
        asked.append(request["do"])
        return {"event": "ended", "text": ""}, lambda: None

    server = link.Server(KEEPER, "key", handle)
    threading.Thread(target=server.serve, daemon=True).start()
    pid = os.getpid()
    ids = dict(keeper=KEEPER, pid=pid, birth=records.process_birth(pid), key="key")
    worker = records.OpenWorker(**ids, session_ref="abc", folder=".", kind="ask")
    path = tmp_path / "home" / "einherjar" / "open" / f"{KEEPER}.json"
    records.replace(path, records.asdict(worker))
    yield path, asked
    server.close()


def run_inside(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    (tmp_path / "inside").mkdir()
    (tmp_path / "inside" / "test_inside.py").write_text(HEAD + body, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent)}
    del env["EINHERJAR_CONFIG_DIR"], env["JORO_VOICE_CONNECTORS"]
    # With this the second pytest cannot know the real folder of whoever runs the tests.
    env.update(dict.fromkeys(MADE_UP, str(tmp_path / "home")))
    options = ["-q", "-p", "conftest", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'b'}"]
    return subprocess.run(
        [sys.executable, "-m", "pytest", *options, "--rootdir=.", "test_inside.py"],
        cwd=tmp_path / "inside",
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.skipif(sys.platform == "darwin", reason="its folder cannot be moved")
@pytest.mark.parametrize("way", WAYS)
def test_every_way_to_the_real_folder_fails_loudly_and_ends_nothing(
    tmp_path: Path, made_up, way: str
) -> None:
    path, asked = made_up
    result = run_inside(tmp_path, WAYS[way])
    assert result.returncode == 1, result.stdout + result.stderr
    assert "the real Einherjar folder" in result.stdout or "to a real worker" in result.stdout
    time.sleep(0.1)
    assert (asked, path.exists()) == ([], True)


@pytest.mark.skipif(sys.platform == "darwin", reason="its folder cannot be moved")
def test_a_test_that_stays_in_its_folder_passes_beside_it(tmp_path: Path, made_up) -> None:
    path, asked = made_up
    result = run_inside(tmp_path, "def test_it():\n    assert paths.config_dir().exists()\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (asked, path.exists()) == ([], True)
