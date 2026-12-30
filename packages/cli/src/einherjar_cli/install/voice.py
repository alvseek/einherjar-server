"""Announce ``einherjar connector`` to Joro's voice, which starts every program announced there."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from einherjar_cli.keeper.records import replace

#: Another folder for voice and for its connectors, as voice itself understands it. For tests.
_VARIABLE = "JORO_VOICE_CONNECTORS"


def connectors_folder() -> Path:
    named = os.environ.get(_VARIABLE, "").strip()
    if named:
        return Path(named)
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Joro" / "voice" / "connectors"


def _announcement() -> Path:
    return connectors_folder() / "einherjar.json"


def _program() -> Path:
    """The full path of this client. Voice starts an .exe only, and no script."""
    started = Path(sys.argv[0]).absolute()
    on_path = Path(shutil.which("einherjar") or started).absolute()
    for path in (started, started.with_suffix(".exe"), on_path):
        if path.name.lower() == "einherjar.exe" and path.is_file():
            return path
    raise RuntimeError("einherjar.exe was not found, so nothing was announced to Joro's voice")


def announce() -> str:
    # Its installer writes this file last and its uninstaller removes it; the folder can stay.
    if not (connectors_folder().parent / "manifest.json").is_file():
        return "Joro's voice is not installed here; nothing was written"
    program = _program()
    command = [str(program), "connector"]
    replace(_announcement(), {"protocol": 1, "name": "einherjar", "command": command})
    return f"announced {program} to Joro's voice; it is used when voice is switched on again"


def withdraw() -> str:
    if not _announcement().is_file():
        return "nothing was announced to Joro's voice"
    _announcement().unlink()
    return "removed the announcement from Joro's voice"
