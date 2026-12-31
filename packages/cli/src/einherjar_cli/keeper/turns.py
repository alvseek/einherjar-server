"""One message to a Claude Code worker, which is opened for it when it is not open."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

from einherjar_cli.keeper import launch, link, records, temporary
from einherjar_cli.keeper.records import KnownWorker, OpenWorker
from einherjar_cli.keeper.service import Start
from einherjar_cli.settings import script_check_is_on
from einherjar_cli.transport.adapters import TurnRequest, open_argv, resolve_worker_command
from einherjar_cli.transport.worker import definition_of, write_worker_files


class WorkerTurn(subprocess.CompletedProcess):
    """How a message to a worker ended: ``reply``, ``question``, ``interrupted`` and so on."""

    def __init__(self, answer: dict) -> None:
        self.event = answer["event"]
        self.answer = answer
        self.session_ref = answer.get("session_ref")
        text = answer.get("text", "")
        is_good = self.event in ("question", "interrupted", "saved", "idle", "answered") or (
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
    env, temp = launch.worker_env(request.kind), ""
    if request.worker is None:  # A definition says all that its worker may do and gets.
        own = temporary.folder_of(request.session_ref)
        env, temp = {**env, **temporary.environment(own)}, str(own)
    return Start(
        argv=resolve_worker_command(open_argv(request, folder, files)),
        folder=str(folder),
        env=env,
        session_ref=request.session_ref,
        kind=request.kind,
        task=request.task,
        agent=request.agent or (known.agent if known else None),
        platform=request.platform,
        model=request.model,
        effort=request.effort,
        unsaved=known.unsaved if known else False,
        unwrapped=known.unwrapped if known else False,
        opened=known.opened if known else 0.0,
        is_limited=request.worker is not None,
        temp=temp,
        user_spoke=known.user_spoke if known else False,
        # A session that an older client opened had tasks of nobody knows whom.
        caller=known.caller if known else None if request.mode == "new" else "",
        checks_scripts=script_check_is_on(),
    )


def _message(request: TurnRequest) -> dict:
    if request.action == "save":
        return {"do": "save"}
    return {
        "do": "turn",
        "prompt": request.prompt,
        "task": request.task,
        "interrupt": request.interrupt,
        # Claude Code names the session in which this command runs.
        "caller": os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
    }


class SharedBusy(RuntimeError):
    """The one shared worker has something to do."""


def _refuse_busy(text: str) -> SharedBusy:
    return SharedBusy(f"{text}. There is only one shared worker; use `einherjar spawn` instead.")


def ready_shared(
    folder: Path, *, model: str | None, effort: str | None, definition: str | None
) -> str | None:
    """Make the shared worker ready for a new task.

    Returns its new session, or ``None`` when one has to be opened: there is none, or the open one
    is in another folder, runs with other options, or was allowed more than it started with.
    """
    worker = next((each for each in records.open_workers() if each.kind == "shared"), None)
    if worker is None:
        return None
    if worker.state != "waiting":
        doing = "waits for an answer" if worker.state == "asking" else "is working"
        raise _refuse_busy(f"the shared worker {doing}: {worker.task or 'no title'}")
    known = records.read_known(worker.session_ref)
    is_same = (
        not worker.has_extra
        and Path(worker.folder) == folder
        and known is not None
        and (known.model, known.effort) == (model, effort)
        and definition_of(worker.session_ref) == definition
    )
    turn = ask_keeper(worker, do="new_session" if is_same else "close")
    if turn.event == "busy":
        raise _refuse_busy(turn.answer["text"])
    if turn.event == "reply":
        return turn.session_ref
    # Closed, or it ended by itself. Its lock is free once its process has gone.
    deadline = time.monotonic() + 10
    while records.process_birth(worker.pid) == worker.birth and time.monotonic() < deadline:
        time.sleep(0.05)
    return None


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
        try:
            keeper, key = launch.open_worker(_start(request, Path(files), known))
        except launch.KeeperError as exc:
            if str(exc) == launch.SHARED_TAKEN:
                raise _refuse_busy(str(exc)) from exc
            raise
        return WorkerTurn(link.call(keeper, key, _message(request)))
