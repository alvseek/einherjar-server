"""A tray icon: ``python -m einherjar_cli.tray <status folder> <workers|shared> <config folder>``.

It is started when there is something to show and ends when there is nothing left.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import webbrowser
from importlib.resources import files
from pathlib import Path

IMAGES = ("running", "warming", "waiting", "asking", "shared-working", "shared-waiting")


def _look(root: Path, which: str):
    from einherjar_cli.keeper.records import open_workers
    from einherjar_cli.tray.activity import read_activity
    from einherjar_cli.tray.workers import view_shared, view_workers

    workers = open_workers()
    if which == "shared":
        return view_shared(workers)
    return view_workers(workers, read_activity(root), time.time())


def _display(icon, look, images: dict) -> None:
    from einherjar_cli.tray.activity import _POLL_SECONDS

    last = lines = None
    try:
        while (view := look()) is not None:
            if last is None or view.image != last.image:
                icon.icon = images[view.image]
            if last is None or view.title != last.title:
                icon.title = view.title
            icon.workers = view.workers
            # Windows gets the menu once and keeps it, so it is rebuilt when a line changes.
            if (now := _lines(view)) != lines:
                icon.update_menu()
            last, lines = view, now
            if not icon.visible:
                icon.visible = True
            time.sleep(_POLL_SECONDS)
    finally:
        icon.stop()


def _lines(view) -> list:
    from einherjar_cli.tray.workers import menu_line

    now = time.time()
    return [
        (worker.keeper, worker.state, menu_line(worker, now), worker.question)
        for worker in view.workers
    ]


def _menu(icon):
    """The workers, each with what can be done to it."""
    from pystray import Menu, MenuItem

    from einherjar_cli.tray.workers import asked, close, force_quit, menu_line

    def say(text: str) -> None:
        icon.notify(text, "Einherjar")

    def run(act, *args):
        # The icon answers nothing while a menu action runs, and closing can take minutes.
        return lambda: threading.Thread(target=act, args=args, daemon=True).start()

    def read(worker) -> None:
        from einherjar_cli.keeper.reading import write_page
        from einherjar_cli.keeper.transcript import NoTranscript

        try:
            webbrowser.open(write_page(worker.session_ref, worker.task).as_uri())
        except (NoTranscript, OSError) as exc:
            say(str(exc))

    def each(act, workers) -> None:
        for worker in workers:
            threading.Thread(target=act, args=(worker,), daemon=True).start()

    def close_all(workers) -> None:
        # One after the other: two that commit in one repository would lock each other out.
        for worker in workers:
            close(worker, say)

    workers = getattr(icon, "workers", ())
    for worker in workers:
        items = [MenuItem("Read the conversation", run(read, worker))]
        if worker.question:
            items.insert(0, MenuItem(asked(worker)[:100], None, enabled=False))
        if worker.state == "waiting":
            items.append(MenuItem("Close", run(close, worker, say)))
        else:
            items.append(MenuItem("Force quit", run(force_quit, worker)))
        yield MenuItem(menu_line(worker, time.time()), Menu(*items))
    waiting = [worker for worker in workers if worker.state == "waiting"]
    if len(workers) > 1:
        yield Menu.SEPARATOR
        if waiting:
            yield MenuItem("Close all waiting", run(close_all, waiting))
        yield MenuItem("Force quit all", run(each, force_quit, workers))


def _run(root: Path, which: str) -> None:
    from einherjar_cli.tray.windows import claim_helper, shell_available

    if sys.platform != "win32" or not shell_available():
        return
    with claim_helper(root) as owner:
        if not owner or _look(root, which) is None:
            return

        from PIL import Image
        from pystray import Icon, Menu

        assets = files("einherjar_cli.tray")
        images = {}
        for name in IMAGES:
            with assets.joinpath(f"{name}.png").open("rb") as file, Image.open(file) as image:
                images[name] = image.convert("RGBA")

        icon = Icon(f"Einherjar {which}", icon=images["running"])
        icon.menu = Menu(lambda: _menu(icon))
        icon.run(setup=lambda active: _display(active, lambda: _look(root, which), images))


if __name__ == "__main__" and len(sys.argv) == 4:
    # Started through the desktop, this process does not have the caller's environment.
    os.environ["EINHERJAR_CONFIG_DIR"] = sys.argv[3]
    _run(Path(sys.argv[1]), sys.argv[2])
