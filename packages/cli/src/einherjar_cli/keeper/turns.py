"""One message to a Claude Code worker, which is opened for it when it is not open."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from einherjar_cli.keeper import launch, link, records
from einherjar_cli.keeper.records import KnownWorker, OpenWorker
from einherjar_cli.keeper.service import Start
from einherjar_cli.transport.adapters import TurnRequest, open_argv, resolve_worker_command
from einherjar_cli.transport.worker import write_worker_files


class WorkerTurn(subprocess.CompletedProcess):
    """How a message to a worker ended: ``reply``, ``question``, ``interrupted`` and so on."""

    def __init__(self, answer: dict) -> None:
        self.event = answer["event"]
        self.answer = answer
        self.session_ref = answer.get("session_ref")
        text = answer.get("text", "")
        is_good = self.event in ("question", "interrupted", "saved", "idle") or (
            self.event == "reply" and not answer.get("is_error")
        )
        super().__init__([], 0 if is_good else 1, text if is_good else "", "" if is_good else text)


def ask_keeper(worker: OpenWorker, **request) -> WorkerTurn:
    return WorkerTurn(link.call(worker.keeper, worker.key, request))


def _start(request: TurnRequest, files: Path, known: KnownWorker | None) -> Start:
    folder = Path(request.folder or (known.folder if known else ".")).resolve()
    if not folder.is_dir():
        raise launch.KeeperError(f"the worker's folder does not exist: {folder}")
    if request.worker is not None:
        write_worker_files(request.worker, files)
    return Start(
        argv=resolve_worker_command(open_argv(request, folder, files)),
        folder=str(folder),
        env=launch.worker_env(request.kind),
        session_ref=request.session_ref,
        kind=request.kind,
        task=request.task,
        model=request.model,
        effort=request.effort,
        unsaved=known.unsaved if known else False,
    )


def _message(request: TurnRequest) -> dict:
    if request.action == "save":
        return {"do": "save"}
    return {
        "do": "turn",
        "prompt": request.prompt,
        "task": request.task,
        "interrupt": request.interrupt,
    }


def run_worker_turn(request: TurnRequest) -> WorkerTurn:
    worker = records.find_open(request.session_ref)
    if (
        worker is not None
        and request.folder
        and Path(request.folder).resolve() != Path(worker.folder)
    ):
        # An open Claude cannot change its folder, but its session can be opened in another one.
        moved = ask_keeper(worker, do="close", save=False)
        if moved.event != "closed":
            return moved
        worker = None
    if worker is not None:
        return ask_keeper(worker, **_message(request))

    known = records.read_known(request.session_ref) if request.mode == "resume" else None
    # Claude reads these files when it starts. A connector can hold one open a little longer.
    with tempfile.TemporaryDirectory(
        prefix="einherjar-worker-", ignore_cleanup_errors=True
    ) as files:
        keeper, key = launch.open_worker(_start(request, Path(files), known))
        return WorkerTurn(link.call(keeper, key, _message(request)))
