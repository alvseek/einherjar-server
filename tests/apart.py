"""Keeps the tests apart from the real Einherjar of whoever runs them.

On 2026-12-30 a test pointed EINHERJAR_CONFIG_DIR at the real folder, and the clean-up after it read
the variable before it was put back and ended two real workers. So this does not trust any test:

- importing it guards the client's own function for that folder: in this process it fails the test
  instead of returning the real one, however the environment was changed;
- no message goes to a keeper that has a file in the real folder;
- Joro's voice starts what lies in its `connectors` folder, so that one is guarded in the same way;
- without a test's own setting, the variable names a folder that does not exist, for children too.
"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

import pytest

from einherjar_cli.state import paths

VARIABLE = "EINHERJAR_CONFIG_DIR"
CONNECTORS = "JORO_VOICE_CONNECTORS"


def _plain(folder: Path | str) -> Path:
    return Path(os.path.normcase(os.path.realpath(folder)))


#: The usual folder, and the one that was set for whoever started the tests.
REAL = {
    _plain(folder)
    for folder in (
        paths.default_config_dir(),
        Path.home() / ".config" / "einherjar",  # Without XDG_CONFIG_HOME, which tests clear.
        os.environ.get(VARIABLE),
    )
    if folder
}


def refuse_real(folder: Path | str) -> None:
    plain = _plain(folder)
    if any(plain == real or real in plain.parents for real in REAL):
        pytest.fail(f"a test reached for the real Einherjar folder or Joro's voice: {plain}")


def _guard(function: Callable[[], Path]) -> Callable[[], Path]:
    def guarded() -> Path:
        folder = function()
        refuse_real(folder)
        return folder

    return guarded


if not hasattr(paths, "is_guarded"):
    os.environ[VARIABLE] = str(Path(tempfile.gettempdir()) / "einherjar-tests-without-a-folder")
    paths.config_dir = _guard(paths.config_dir)
    paths.is_guarded = True

from einherjar_cli.install import voice  # noqa: E402 - from here on all take the guarded function
from einherjar_cli.keeper import link, records  # noqa: E402

os.environ.pop(CONNECTORS, None)
REAL.add(_plain(voice.connectors_folder().parent))
os.environ[CONNECTORS] = str(Path(tempfile.gettempdir()) / "einherjar-tests-without-voice")
voice.connectors_folder = _guard(voice.connectors_folder)

_call = link.call


def _call_no_real_one(keeper: str, key: str, request: dict) -> dict:
    if any((real / "open" / f"{keeper}.json").exists() for real in REAL):
        pytest.fail(f"a test sent {request.get('do')!r} to a real worker")
    return _call(keeper, key, request)


link.call = _call_no_real_one


def check() -> None:
    """Fails when the folder is the real one now, or when a module has an unguarded way to it."""
    paths.config_dir()
    for name, module in list(sys.modules.items()):
        if name.startswith("einherjar_cli"):
            if getattr(module, "config_dir", paths.config_dir) is not paths.config_dir:
                pytest.fail(f"{name} took config_dir before it was guarded")


def end_workers(folder: Path) -> None:
    """End the workers that a test left open in its own folder, and never any other."""
    refuse_real(folder)
    check()
    for path in (folder / "open").glob("*.json"):
        worker = records._load(path, records.OpenWorker)
        if worker is not None and worker.pid != os.getpid():
            with suppress(link.NotReachable):
                link.call(worker.keeper, worker.key, {"do": "kill"})
