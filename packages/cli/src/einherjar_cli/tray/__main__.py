"""Short-lived Windows tray process, launched by active Einherjar waits."""

from __future__ import annotations

import sys
import time
from importlib.resources import files
from pathlib import Path

from einherjar_cli.tray.activity import _POLL_SECONDS, read_activity
from einherjar_cli.tray.windows import claim_helper, shell_available


def _display(icon, root: Path, images: dict) -> None:
    last_warming = None
    last_title = None
    try:
        while (status := read_activity(root)).workers:
            if status.warming != last_warming:
                icon.icon = images[status.warming]
                last_warming = status.warming
            title = status.tooltip(time.time())
            if title != last_title:
                icon.title = title
                last_title = title
            if not icon.visible:
                icon.visible = True
            time.sleep(_POLL_SECONDS)
    finally:
        icon.stop()


def _run(root: Path) -> None:
    if sys.platform != "win32" or not shell_available():
        return
    with claim_helper(root) as owner:
        if not owner or not read_activity(root).workers:
            return

        from PIL import Image
        from pystray import Icon

        assets = files("einherjar_cli.tray")
        images = {}
        for warming, name in ((False, "running.png"), (True, "warming.png")):
            with assets.joinpath(name).open("rb") as file, Image.open(file) as image:
                images[warming] = image.convert("RGBA")

        icon = Icon("Einherjar", icon=images[False])
        icon.run(setup=lambda active: _display(active, root, images))


if __name__ == "__main__" and len(sys.argv) == 2:
    _run(Path(sys.argv[1]))
