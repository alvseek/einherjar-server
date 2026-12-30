"""The fleet client: one executable that signs in, records a consult, spawns it, and closes it.

The CLI is the only writer of the registry and the only thing that starts an agent. A session row
is written before the spawn so a crash leaves evidence, and a registry failure buffers the row and
lets the consult run: visibility must never block the work.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, TextIO

from einherjar_cli.auth.login import login as run_login
from einherjar_cli.auth.tokens import TokenStore
from einherjar_cli.keeper import commands, records, refs
from einherjar_cli.keeper.turns import SharedBusy, WorkerTurn, ready_shared
from einherjar_cli.parent_warming import warm_parent_during_wait
from einherjar_cli.registry.client import RegistryClient, RegistryError
from einherjar_cli.settings import ClientSettings
from einherjar_cli.state.machine import machine_id, machine_label
from einherjar_cli.state.paths import turn_dir
from einherjar_cli.state.pending import PendingBuffer
from einherjar_cli.transport.adapters import (
    Mode,
    PlatformError,
    TurnRequest,
    calling_opencode_session,
    create_session,
    detect_platform,
    is_opencode_session_ref,
    platform_for_ref,
    refuse_other_platform,
    refuse_worker_platform,
    resolve_effort,
    resolve_model,
    run_turn,
)
from einherjar_cli.transport.session_context import ContextUsage, read_context_usage
from einherjar_cli.transport.worker import (
    WorkerDefinition,
    WorkerError,
    load_worker,
    refuse_plain_resume,
    remember_worker,
)
from einherjar_cli.tray.activity import worker_tray_wait

WRAP_PROMPT = (
    "Please run your wrap-up procedure now: save your episodic memory and conclude this session "
    "cleanly."
)

Runner = Callable[[TurnRequest], subprocess.CompletedProcess]


@dataclass(frozen=True)
class Target:
    platform: str
    mode: Mode
    ref: str


def new_session_ref(platform: str) -> str:
    value = str(uuid.uuid4())
    return f"ses_{value.replace('-', '')}" if platform == "opencode" else value


def resolve_target(target: str) -> Target:
    """A ref names its own platform; a name is a new session on the detected one."""
    platform = platform_for_ref(target)
    if platform is not None:
        return Target(platform, "resume", target)
    detected = detect_platform()
    return Target(detected, "new", new_session_ref(detected))


def domain_of(target: str) -> str | None:
    """The agent id a name refers to. ``None`` for a ref, which is already a session."""
    if platform_for_ref(target) is not None:
        return None
    return target.strip().lower().replace(" ", "-")


def project_name(cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        cwd=str(cwd) if cwd else None,
    )
    if result.returncode == 0 and result.stdout.strip():
        return Path(result.stdout.strip()).name
    return Path(cwd or os.getcwd()).name


def awaken_prompt(domain: str, prompt: str, settings: ClientSettings) -> str:
    """The one served shape of an awakening. There is no installed form to fall back to."""
    return (
        f"Awaken as the {domain} agent: fetch the awaken-coder procedure from the served coding "
        f"overlay ({settings.project_mcp_url}) and follow it.\n\n"
        f"After awakening, respond to this request:\n\n---\n{prompt}\n---\n"
    )


def _turn_prompt(target: Target, domain: str | None, prompt: str, settings: ClientSettings) -> str:
    """Only a new, named fleet agent awakens; anonymous sessions and resumes do not."""
    if target.mode == "new" and domain is not None:
        return awaken_prompt(domain, prompt, settings)
    return prompt


def _worker_for(
    target: Target, domain: str | None, worker_path: str | None
) -> WorkerDefinition | None:
    """The definition this turn runs from, refusing every use that could not keep its limits."""
    if worker_path is None:
        # A worker that is open has its limits already.
        is_resume = target.platform == "claude" and target.mode == "resume"
        if is_resume and records.find_open(target.ref) is None:
            refuse_plain_resume(target.ref)
        return None
    refuse_worker_platform(target.platform)
    if domain is not None:
        raise WorkerError(
            "--worker takes a session ref, not an agent name: start the worker with "
            "einherjar spawn --worker <file>"
        )
    return load_worker(worker_path)


def _kind_of(known: records.KnownWorker | None, domain: str | None) -> str:
    if known is None:
        return "spawn" if domain is None else "ask"
    # A task that the shared worker has put away goes on in a worker of its own.
    return "spawn" if known.kind == "shared" else known.kind


def ensure_session(target: Target, title: str) -> None:
    """A new session has to exist before its ref is printed.

    Claude creates one from ``--session-id``, so only OpenCode needs asking; a resume must never
    create anything, because the ref it carries is meant to name an existing conversation.
    """
    if target.platform == "opencode" and target.mode == "new":
        create_session(target.ref, directory=os.getcwd(), title=title or None)


def _row(target: Target, *, project: str, theme: str, domain: str | None) -> dict:
    return {
        "machine": machine_id(),
        "machine_label": machine_label(),
        "session_ref": target.ref,
        "platform": target.platform,
        "project": project,
        "domain": domain,
        "theme": theme or None,
    }


async def _record(
    registry: RegistryClient,
    buffer: PendingBuffer,
    row: dict,
    err: TextIO,
) -> dict | None:
    """Write the row, or buffer it and let the consult proceed. Returns the stored row."""
    try:
        return await registry.create_session(row)
    except RegistryError as exc:
        print(f"warning: {exc}; the row is buffered and will be replayed", file=err)
        buffer.append({"action": "create", "row": row})
        return None


def _sender(registry: RegistryClient):
    """The buffered-record sender: create, and close if the turn finished while it was queued."""

    async def send(record: dict) -> None:
        row = record.get("row", record)
        created = await registry.create_session(row)
        if record.get("action") == "close":
            await registry.update_session(
                created["uuid"],
                status=record.get("status", "completed"),
                error=record.get("error"),
            )

    return send


async def _close_turn(
    registry: RegistryClient,
    buffer: PendingBuffer,
    stored: dict | None,
    row: dict,
    err: TextIO,
    status: str,
    detail: str = "",
) -> None:
    """Close a turn through the registry, or queue its terminal update for replay.

    A failure after a successful create needs the same durable retry as a failed create.
    Tracking failure must not change the turn's result or leave its terminal update lost.
    """
    error = (detail or "")[-2000:] or None
    if stored is not None:
        try:
            await registry.update_session(stored["uuid"], status=status, error=error)
            return
        except RegistryError as exc:
            print(f"warning: could not mark the row {status}: {exc}; close buffered", file=err)
    buffer.append({"action": "close", "row": row, "status": status, "error": error})


#: How long a finished turn waits for the registry before its row is left for the next command.
_REGISTRY_SECONDS = 3


class _Tracking:
    """The registry row of one turn, written beside the turn: it must never hold a worker up."""

    def __init__(
        self, registry: RegistryClient, buffer: PendingBuffer, row: dict, err: TextIO
    ) -> None:
        self._registry, self._buffer, self._row, self._err = registry, buffer, row, err
        self._recording = asyncio.create_task(self._begin())

    async def _begin(self) -> dict | None:
        try:
            await self._buffer.flush(_sender(self._registry))
        except Exception as exc:  # noqa: BLE001 - a corrupt buffer must not block the turn
            print(f"warning: pending rows were left untouched: {exc}", file=self._err)
        return await _record(self._registry, self._buffer, self._row, self._err)

    async def _finish(self, status: str, detail: str) -> None:
        stored = await self._recording
        await _close_turn(
            self._registry, self._buffer, stored, self._row, self._err, status, detail
        )

    async def close(self, status: str, detail: str = "") -> None:
        try:
            await asyncio.wait_for(self._finish(status, detail), _REGISTRY_SECONDS)
        except TimeoutError:
            # The registry keeps one row for each session, so sending it twice does no harm.
            error = detail[-2000:] or None
            self._buffer.append(
                {"action": "close", "row": self._row, "status": status, "error": error}
            )
            print("warning: the registry is slow; the row is buffered", file=self._err)


async def ask(
    target_text: str,
    *,
    prompt: str,
    theme: str = "",
    model: str | None = None,
    effort: str | None = None,
    worker: str | None = None,
    folder: str | None = None,
    interrupt: bool = False,
    warm_parent: bool = False,
    settings: ClientSettings | None = None,
    registry: RegistryClient,
    buffer: PendingBuffer | None = None,
    runner: Runner = run_turn,
    project: str | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    return await _ask(
        resolve_target(target_text),
        domain_of(target_text),
        prompt=prompt,
        theme=theme,
        model=model,
        effort=effort,
        worker=worker,
        folder=folder,
        interrupt=interrupt,
        warm_parent=warm_parent,
        settings=settings,
        registry=registry,
        buffer=buffer,
        runner=runner,
        project=project,
        out=out,
        err=err,
    )


async def _ask(
    target: Target,
    domain: str | None,
    *,
    prompt: str,
    theme: str = "",
    model: str | None = None,
    effort: str | None = None,
    worker: str | None = None,
    folder: str | None = None,
    interrupt: bool = False,
    kind: str | None = None,
    warm_parent: bool = False,
    settings: ClientSettings | None = None,
    registry: RegistryClient,
    buffer: PendingBuffer | None = None,
    runner: Runner = run_turn,
    project: str | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    settings = settings or ClientSettings.load()
    buffer = buffer or PendingBuffer()
    known = records.read_known(target.ref) if target.mode == "resume" else None
    if known is not None:
        model = known.model if model is None else model
        effort = known.effort if effort is None else effort
    try:
        if folder is not None or interrupt:
            refuse_other_platform(target.platform)
        if folder is not None and not Path(folder).is_dir():
            raise PlatformError(f"--folder is not a folder: {folder}")
        definition = _worker_for(target, domain, worker)
        if definition is not None:
            model = definition.model if model is None else model
            effort = definition.effort if effort is None else effort
        resolved_model = resolve_model(target.platform, model)
        resolved_effort = resolve_effort(target.platform, effort)
        if definition is not None:
            remember_worker(target.ref, worker)
    except (PlatformError, WorkerError) as exc:
        print(str(exc), file=err)
        return 1

    place = Path(folder or (known.folder if known else os.getcwd()))
    row = _row(
        target,
        project=project or project_name(place if place.is_dir() else None),
        theme=theme,
        domain=domain,
    )
    text = _turn_prompt(target, row["domain"], prompt, settings)
    request = TurnRequest(
        platform=target.platform,
        mode=target.mode,
        session_ref=target.ref,
        prompt=text,
        model=resolved_model,
        effort=resolved_effort,
        worker=definition,
        folder=folder,
        kind=kind or _kind_of(known, domain),
        task=theme,
        agent=domain,
        interrupt=interrupt,
    )
    return await _run(
        target,
        row,
        lambda: runner(request),
        title=theme,
        warm_parent=warm_parent,
        registry=registry,
        buffer=buffer,
        out=out,
        err=err,
    )


async def _run(
    target: Target,
    row: dict,
    turn: Callable[[], subprocess.CompletedProcess],
    *,
    title: str = "",
    warm_parent: bool = False,
    is_whole: bool = False,
    registry: RegistryClient,
    buffer: PendingBuffer,
    out: TextIO,
    err: TextIO,
) -> int:
    """Record one turn, wait for it, and print what came of it."""
    tracking = _Tracking(registry, buffer, row, err)
    started = datetime.now(timezone.utc).astimezone()
    try:
        await asyncio.to_thread(ensure_session, target, title)
        has_keeper = target.platform == "claude"
        with worker_tray_wait(has_keeper) as report, warm_parent_during_wait(warm_parent, report):
            result = await asyncio.to_thread(turn)
    except Exception as exc:  # noqa: BLE001 - a spawn that cannot start must close its row
        await tracking.close("failed", str(exc))
        print(f"the turn could not start: {exc}", file=err)
        return 1

    if result.returncode != 0:
        await tracking.close("failed", result.stderr or "")
        print(result.stderr or "the turn failed", file=err)
        usage = await asyncio.to_thread(read_context_usage, target.ref)
        print(_context_line(usage), file=err)
        return 1

    await tracking.close("completed")
    if isinstance(result, WorkerTurn) and result.event != "reply":
        print(commands.describe(target.ref, result, is_whole=is_whole), file=out)
        return 0

    answer = result.stdout or ""
    if isinstance(result, WorkerTurn) and result.answer.get("earlier"):
        answer = f"(Said earlier, by itself:)\n{result.answer['earlier']}\n\n{answer}"
    output = append_reply(target.ref, answer)
    finished = datetime.now(timezone.utc).astimezone()
    usage = await asyncio.to_thread(read_context_usage, target.ref)
    print(target.ref, file=out)
    print(
        envelope(
            ref=target.ref,
            platform=target.platform,
            status="completed",
            answer=answer,
            output_path=output,
            started=started,
            finished=finished,
            context_usage=usage,
        ),
        file=out,
        end="",
    )
    return 0


async def wrap_up(
    ref: str,
    *,
    settings: ClientSettings | None = None,
    registry: RegistryClient,
    runner: Runner = run_turn,
    project: str | None = None,
    buffer: PendingBuffer | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    settings = settings or ClientSettings.load()
    buffer = buffer or PendingBuffer()
    platform = platform_for_ref(ref)
    if platform is None:
        print(
            "wrap-up requires an existing session ref (UUID or ses_...), not an agent name",
            file=err,
        )
        return 1
    target = Target(platform, "resume", ref)
    known = records.read_known(ref)
    if known is not None and known.kind != "ask":
        print(
            f"session {ref} was not started as an agent (`ask`), so it has no memory to save to",
            file=err,
        )
        return 1
    try:
        _worker_for(target, None, None)
    except WorkerError as exc:
        print(str(exc), file=err)
        return 1
    row = _row(target, project=project or project_name(), theme="wrap-up", domain=None)
    tracking = _Tracking(registry, buffer, row, err)

    try:
        result = await asyncio.to_thread(
            runner,
            TurnRequest(
                target.platform, "resume", target.ref, WRAP_PROMPT, action="save", kind="ask"
            ),
        )
    except Exception as exc:  # noqa: BLE001 - a spawn that cannot start must close its row
        await tracking.close("failed", str(exc))
        print(f"the wrap-up turn could not start: {exc}", file=err)
        return 1
    if result.returncode == 0:
        await tracking.close("completed")
    else:
        await tracking.close("failed", result.stderr or "")
    if result.returncode != 0:
        print(result.stderr or "the wrap-up turn failed", file=err)
        return 1
    print(result.stdout, end="" if result.stdout.endswith("\n") else "\n", file=out)
    return 0


async def sessions(
    *,
    registry: RegistryClient,
    project: str | None = None,
    status: str | None = None,
    buffer: PendingBuffer | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    buffer = buffer or PendingBuffer()
    try:
        await buffer.flush(_sender(registry))
    except Exception as exc:  # noqa: BLE001 - a corrupt buffer is reported, not fatal
        print(f"warning: pending rows were left untouched: {exc}", file=err)
    rows = await registry.list_sessions(project=project, status=status)
    if not rows:
        print("no recorded consults", file=out)
        return 0
    for row in rows:
        print(
            f"{row['session_ref']}  {row['platform']:<8}  {row['status']:<9}  "
            f"{(row.get('theme') or ''):<24}  {row.get('machine_label') or row['machine']}",
            file=out,
        )
    return 0


SEPARATOR = "-" * 60


def log_path(ref: str) -> Path:
    """The log of every reply this session has produced, in order."""
    return turn_dir() / f"{ref}.out"


def result_path(ref: str) -> Path:
    """A historical detached client's envelope; retained for read compatibility only."""
    return turn_dir() / f"{ref}.result.md"


def append_reply(ref: str, text: str) -> Path:
    """Add one turn's reply to the session log. A log is appended to; an envelope is replaced."""
    path = log_path(ref)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return path


def _context_line(usage: ContextUsage | None) -> str:
    if usage is None:
        return "context:    unknown"
    used, limit = usage.input_tokens, usage.input_limit
    line = f"context:    {used:,} / {limit:,} tokens ({used / limit:.1%})"
    if used * 3 > limit * 2:
        line += "; start a fresh session if more work is needed."
    return line


def envelope(
    *,
    ref: str,
    platform: str,
    status: str,
    answer: str,
    output_path: Path,
    started: datetime,
    finished: datetime | None = None,
    error: str | None = None,
    context_usage: ContextUsage | None = None,
) -> str:
    """What one turn hands back: who it was, how it ended, where the log is, the reply."""
    head = [
        f"ref:        {ref}",
        f"platform:   {platform}",
        f"status:     {status}",
        f"bytes:      {len(answer.encode('utf-8')):,}",
        f"started:    {started.isoformat(timespec='seconds')}",
    ]
    if finished is not None:
        head.append(f"finished:   {finished.isoformat(timespec='seconds')}")
    head.append(f"output:     {output_path}")
    head.append(_context_line(context_usage))
    if error:
        head.append(f"error:      {error}")
    body = answer if answer.endswith("\n") or not answer else answer + "\n"
    return "\n".join(head) + "\n" + SEPARATOR + "\n" + body


async def spawn(
    *,
    prompt: str,
    theme: str = "",
    model: str | None = None,
    effort: str | None = None,
    worker: str | None = None,
    folder: str | None = None,
    warm_parent: bool = False,
    settings: ClientSettings | None = None,
    registry: RegistryClient,
    buffer: PendingBuffer | None = None,
    project: str | None = None,
    runner: Runner = run_turn,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    """Start a fresh anonymous session, without the fleet awakening instruction."""
    platform = detect_platform()
    target = Target(platform, "new", new_session_ref(platform))
    options = dict(
        prompt=prompt,
        theme=theme,
        model=model,
        effort=effort,
        worker=worker,
        folder=folder,
        warm_parent=warm_parent,
        settings=settings,
        registry=registry,
        buffer=buffer,
        project=project,
        out=out,
        err=err,
    )
    return await _ask(target, None, runner=runner, **options)


async def shared_worker(
    *,
    prompt: str,
    theme: str = "",
    model: str | None = None,
    effort: str | None = None,
    worker: str | None = None,
    folder: str | None = None,
    err: TextIO = sys.stderr,
    **options,
) -> int:
    """Give a task to this machine's one shared worker, in a session of its own."""
    place = Path(folder or os.getcwd()).resolve()
    try:
        definition = load_worker(worker) if worker is not None else None
        if definition is not None:
            model = definition.model if model is None else model
            effort = definition.effort if effort is None else effort
        ref = await asyncio.to_thread(
            ready_shared,
            place,
            model=resolve_model("claude", model),
            effort=resolve_effort("claude", effort),
            definition=str(Path(worker).resolve()) if worker is not None else None,
        )
    except (PlatformError, WorkerError, SharedBusy) as exc:
        print(str(exc), file=err)
        return 1
    target = Target("claude", "resume", ref) if ref else Target("claude", "new", str(uuid.uuid4()))
    return await _ask(
        target,
        None,
        prompt=prompt,
        theme=theme,
        model=model,
        effort=effort,
        worker=worker,
        folder=str(place),
        kind="shared",
        err=err,
        **options,
    )


async def answer(
    ref: str,
    args: argparse.Namespace,
    *,
    registry: RegistryClient,
    buffer: PendingBuffer | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    """``allow``, ``deny`` and ``wait``: each goes on waiting for an open worker."""
    worker = records.find_open(ref)
    if worker is None:
        print(f"no open worker has the session ref {ref}; see `einherjar workers`", file=err)
        return 1
    target = Target("claude", "resume", worker.session_ref)
    row = _row(target, project=project_name(Path(worker.folder)), theme=worker.task, domain=None)
    return await _run(
        target,
        row,
        lambda: commands.answer_worker(worker, args),
        is_whole=getattr(args, "whole", False),
        registry=registry,
        buffer=buffer or PendingBuffer(),
        out=out,
        err=err,
    )


async def result(
    ref: str,
    *,
    full: bool = False,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    """Read a historical envelope or the reply log.

    Current blocking turns print their envelope and append the log. A legacy envelope can predate
    a newer blocking resume; callers must use that command's result to judge the current turn.
    """
    envelope_file = result_path(ref)
    log_file = log_path(ref)
    if full or not envelope_file.is_file():
        path = log_file
    else:
        path = envelope_file
    if not path.is_file():
        print(f"no recorded output for {ref}", file=err)
        return 1
    print(path.read_text(encoding="utf-8"), end="", file=out)
    return 0


# --- the command line -----------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="einherjar", description="The fleet client.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("login", help="sign in once for this machine")

    ask_p = sub.add_parser("ask", help="consult a teammate and wait")
    ask_p.add_argument("target", help="an agent name, a session ref, or the beginning of one")
    ask_p.add_argument("--prompt", required=True)
    ask_p.add_argument("--theme", default="")
    ask_p.add_argument("--model", default=None)
    ask_p.add_argument(
        "--effort", default=None, help="Claude Code effort level; refused on OpenCode"
    )
    ask_p.add_argument(
        "--worker", metavar="FILE", help="resume a Claude Code session from a worker definition"
    )
    ask_p.add_argument("--folder", help="the folder to work in; moves an open Claude Code worker")
    ask_p.add_argument(
        "--interrupt", action="store_true", help="take the place of what the worker is doing"
    )
    ask_p.add_argument("--warm-parent", action="store_true", help="warm an eligible parent")

    spawn_p = sub.add_parser("spawn", help="start a fresh session without fleet awakening")
    spawn_p.add_argument("--prompt", required=True)
    spawn_p.add_argument("--theme", default="")
    spawn_p.add_argument("--model", default=None)
    spawn_p.add_argument(
        "--effort", default=None, help="Claude Code effort level; refused on OpenCode"
    )
    spawn_p.add_argument(
        "--worker", metavar="FILE", help="start Claude Code from a worker definition (JSON)"
    )
    spawn_p.add_argument("--folder", help="the folder to work in; the current one when left out")
    spawn_p.add_argument("--warm-parent", action="store_true", help="warm an eligible parent")

    shared_p = sub.add_parser(
        "shared-worker", help="give a quick task to the one shared worker; refused while it works"
    )
    shared_p.add_argument("--claude", action="store_true", help="on Claude Code, the default")
    shared_p.add_argument("--prompt", required=True)
    shared_p.add_argument("--theme", default="")
    shared_p.add_argument("--model", default=None)
    shared_p.add_argument("--effort", default=None)
    shared_p.add_argument("--worker", metavar="FILE", help="a worker definition (JSON)")
    shared_p.add_argument("--folder", help="the folder to work in; the current one when left out")

    result_p = sub.add_parser("result", help="read a turn's envelope or its whole log")
    result_p.add_argument("ref")
    result_p.add_argument(
        "--full", action="store_true", help="print the log of every turn instead of the envelope"
    )

    context_p = sub.add_parser("context", help="read the latest measured OpenCode context")
    context_p.add_argument("ref", nargs="?", help="session ref; defaults to this OpenCode session")

    wrap_p = sub.add_parser("wrap-up", help="let a teammate save its memory; no commit or push")
    wrap_p.add_argument("ref")

    commands.add_parsers(sub)

    sessions_p = sub.add_parser("sessions", help="list recorded consults")
    sessions_p.add_argument("--project", default=None)
    sessions_p.add_argument("--status", default=None)

    install_p = sub.add_parser(
        "install", help="wire the MCP server into a harness, or the workers into Joro's voice"
    )
    install_p.add_argument("--harness", choices=["claude", "opencode", "joro-voice"], required=True)

    uninstall_p = sub.add_parser("uninstall", help="undo an install that would outlive the client")
    uninstall_p.add_argument("--harness", choices=["joro-voice"], required=True)

    sub.add_parser("connector", help="for Joro's voice, which starts it: speaks JSON lines")

    return parser


def complete_refs(args: argparse.Namespace) -> None:
    """Replace the beginning of a session ref by the whole one.

    Every command that takes a session takes it as ``ref``, or as ``target`` when it can be an
    agent's name too. So this one place serves them all.
    """
    if getattr(args, "ref", None) is not None:
        args.ref = refs.complete(args.ref)
    if getattr(args, "target", None) is not None:
        args.target = refs.complete(args.target, may_be_agent=True)


async def _main(args: argparse.Namespace) -> int:
    try:
        complete_refs(args)
    except refs.RefError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.command == "context":
        ref = args.ref if args.ref is not None else calling_opencode_session()
        if ref is None:
            print("Could not identify this OpenCode session. Pass a session ref.", file=sys.stderr)
            return 1
        if platform_for_ref(ref) != "claude" and not is_opencode_session_ref(ref):
            print("Pass a valid session ref.", file=sys.stderr)
            return 1
        print(_context_line(await asyncio.to_thread(read_context_usage, ref)))
        return 0

    settings = ClientSettings.load()
    store = TokenStore()

    if args.command == "login":
        tokens = await run_login(
            issuer=settings.issuer,
            client_id=settings.client_id,
            resource=settings.resource,
            redirect_uri=settings.redirect_uri,
            store=store,
        )
        print(f"signed in; token valid until {int(tokens.expires_at)}")
        return 0

    if args.command == "install":
        from einherjar_cli.install import harness, voice

        is_voice = args.harness == "joro-voice"
        print(voice.announce() if is_voice else harness.install_for(args.harness))
        return 0

    if args.command == "uninstall":
        from einherjar_cli.install import voice

        print(voice.withdraw())
        return 0

    if args.command == "result":
        return await result(args.ref, full=args.full)

    if args.command in commands.LOCAL:
        return await asyncio.to_thread(commands.run, args)

    async with RegistryClient(
        base_url=settings.base_url,
        store=store,
        issuer=settings.issuer,
        client_id=settings.client_id,
        resource=settings.resource,
    ) as registry:
        if args.command == "spawn":
            return await spawn(
                prompt=args.prompt,
                theme=args.theme,
                model=args.model,
                effort=args.effort,
                worker=args.worker,
                folder=args.folder,
                warm_parent=args.warm_parent,
                settings=settings,
                registry=registry,
            )
        if args.command == "shared-worker":
            return await shared_worker(
                prompt=args.prompt,
                theme=args.theme,
                model=args.model,
                effort=args.effort,
                worker=args.worker,
                folder=args.folder,
                settings=settings,
                registry=registry,
            )
        if args.command in commands.ANSWERS:
            return await answer(args.ref, args, registry=registry)
        if args.command == "ask":
            return await ask(
                args.target,
                prompt=args.prompt,
                theme=args.theme,
                model=args.model,
                effort=args.effort,
                worker=args.worker,
                folder=args.folder,
                interrupt=args.interrupt,
                warm_parent=args.warm_parent,
                settings=settings,
                registry=registry,
            )
        if args.command == "wrap-up":
            return await wrap_up(args.ref, settings=settings, registry=registry)
        if args.command == "sessions":
            return await sessions(registry=registry, project=args.project, status=args.status)
    return 1


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "connector":
        from einherjar_cli.keeper import connector

        connector.run()
    raise SystemExit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
