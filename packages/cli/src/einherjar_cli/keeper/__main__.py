"""The keeper program: ``python -m einherjar_cli.keeper <keeper id> <config folder>``."""

from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from pathlib import Path

_OPEN_SECONDS = 60


def main(keeper_id: str, folder: str) -> None:
    # Started through the desktop, this process does not have the caller's environment.
    os.environ["EINHERJAR_CONFIG_DIR"] = folder

    from einherjar_cli.keeper import link, records, temporary
    from einherjar_cli.keeper.launch import OPEN_ALREADY, SHARED_TAKEN, claim_shared, key_file
    from einherjar_cli.keeper.launch import opening as launching
    from einherjar_cli.keeper.service import Keeper, Start, run_clock
    from einherjar_cli.tray.activity import show_icon

    key = key_file(keeper_id).read_text(encoding="ascii")
    opened = threading.Event()
    lock = threading.Lock()
    keeper: Keeper | None = None

    def handle(request: dict):
        nonlocal keeper
        if request.get("do") != "open":
            if keeper is None:
                return {"event": "refused", "text": "not open yet"}, lambda: None
            return keeper.handle(request)
        with lock:
            if keeper is not None:
                return {"event": "refused", "text": "open already"}, lambda: None
            start = Start(**request["start"])
            if start.kind == "shared" and not claim_shared():
                return {"event": "refused", "text": SHARED_TAKEN}, lambda: None
            pid = os.getpid()
            worker = records.OpenWorker(
                keeper=keeper_id,
                pid=pid,
                birth=records.process_birth(pid) or 0,
                key=key,
                session_ref=start.session_ref,
                folder=start.folder,
                kind=start.kind,
                task=start.task,
                agent=start.agent,
                platform=start.platform,
            )
            try:
                with launching():
                    if records.find_open(start.session_ref) is not None:
                        return {"event": "refused", "text": OPEN_ALREADY}, lambda: None
                    keeper = Keeper(worker, start)
            except OSError as exc:
                records.remove_open(keeper_id)
                os_error = {"event": "refused", "text": f"Claude could not start: {exc}"}
                threading.Timer(1, os._exit, (1,)).start()
                return os_error, lambda: None
            opened.set()
            return {"event": "opened"}, lambda: None

    def talk(line: link.Line) -> None:
        if keeper is not None:
            keeper.talk(line)

    server = link.Server(keeper_id, key, handle, talk)
    threading.Thread(target=server.serve, daemon=True).start()
    if not opened.wait(_OPEN_SECONDS):
        return
    claude_home = keeper.claude_home
    threading.Thread(target=temporary.clean, args=(claude_home, time.time()), daemon=True).start()
    icon = "shared" if keeper.worker.kind == "shared" else "workers"
    run_clock(keeper, lambda: show_icon(icon))
    server.finish()


if __name__ == "__main__" and len(sys.argv) == 3:
    try:
        main(sys.argv[1], sys.argv[2])
    except Exception:  # noqa: BLE001 - there is no console, so the reason goes into a file
        log = Path(sys.argv[2]) / "keeper-error.log"
        log.write_text(traceback.format_exc(), encoding="utf-8")
        sys.exit(1)
