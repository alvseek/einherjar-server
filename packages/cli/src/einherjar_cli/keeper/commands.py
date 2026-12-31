"""The commands for workers that are open: list, stop, answer, close."""

from __future__ import annotations

import argparse
import json
import sys
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from typing import TextIO

from einherjar_cli.keeper import link, records, temporary
from einherjar_cli.keeper.asking import for_terminal
from einherjar_cli.keeper.reading import write_page
from einherjar_cli.keeper.records import OpenWorker
from einherjar_cli.keeper.transcript import NoTranscript
from einherjar_cli.keeper.turns import WorkerTurn, ask_keeper

#: Commands that need neither the registry nor a sign-in, so that nothing slows a stop down.
LOCAL = ("workers", "stop", "close-worker", "ask-user", "read")
#: Commands that go on waiting for the worker, like ``ask``.
ANSWERS = ("allow", "deny", "wait")
_LISTED_DAYS = 7
_LISTED_CALLS = 3
_SHORT = 300
#: From here on the list says how much a worker has in its folder for temporary files.
_MANY_BYTES = 100_000_000


def add_parsers(sub) -> None:
    list_p = sub.add_parser("workers", help="list this machine's Claude Code workers")
    list_p.add_argument("--json", action="store_true")

    stop_p = sub.add_parser("stop", help="interrupt a worker; it stays open")
    stop_p.add_argument("ref", nargs="?")
    stop_p.add_argument("--all", action="store_true", help="interrupt every worker")

    allow_p = sub.add_parser("allow", help="say yes to a worker's question and wait on")
    allow_p.add_argument("ref")
    allow_p.add_argument("question", nargs="?", help="its id, as shown with it")
    deny_p = sub.add_parser("deny", help="say no to a worker's question and wait on")
    deny_p.add_argument("ref")
    deny_p.add_argument("question", nargs="?", help="its id, as shown with it")
    deny_p.add_argument("reason", nargs="?", default="")
    wait_p = sub.add_parser("wait", help="wait for what an open worker says next")
    wait_p.add_argument("ref")
    wait_p.add_argument("--whole", action="store_true", help="show a long question to its end")

    user_p = sub.add_parser("ask-user", help="mark a worker's question as brought to the user")
    user_p.add_argument("ref")
    user_p.add_argument("question", nargs="?", help="its id, as shown with it")

    read_p = sub.add_parser("read", help="open a worker's conversation as a page to read")
    read_p.add_argument("ref")

    close_p = sub.add_parser(
        "close-worker", help="let an agent save, commit and push its own work, then close it"
    )
    close_p.add_argument("ref")
    close_p.add_argument(
        "--no-save", action="store_true", help="close without saving, committing or pushing"
    )


def describe(ref: str, turn: WorkerTurn, *, is_whole: bool = False) -> str:
    """What came of a message when it was not a reply. ``is_whole``: however long it is."""
    ref = turn.session_ref or ref
    if turn.event == "question":
        lines = [
            f"ref:        {ref}",
            "status:     asks for permission, and waits",
            f"question:   {for_terminal(turn.answer['text'], ref, is_whole)}",
        ]
        if turn.answer.get("reason"):
            lines.append(f"reason:     {turn.answer['reason']}")
        lines += [f"folder:     {folder}" for folder in turn.answer.get("folders", ())]
        # A yes allows this too, until the worker is closed.
        lines += [f"and later:  {each}" for each in turn.answer.get("also", ())]
        if turn.answer.get("more"):
            lines.append(f"behind it:  {turn.answer['more']} more, shown once this is answered")
        this = f"{ref} {turn.answer.get('id', '')}"
        lines.append(f'answer:     einherjar allow {this}   or   einherjar deny {this} "<reason>"')
        return "\n".join(lines)
    return f"ref:        {ref}\nstatus:     {turn.event}\n{turn.answer.get('text', '')}"


def answer_worker(worker: OpenWorker, args: argparse.Namespace) -> WorkerTurn:
    if args.command == "wait":
        return ask_keeper(worker, do="wait")
    return ask_keeper(
        worker,
        do="answer",
        question=args.question,
        allow=args.command == "allow",
        reason=getattr(args, "reason", ""),
    )


def run(args: argparse.Namespace, *, out: TextIO | None = None, err: TextIO | None = None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    if args.command == "workers":
        return _list(args.json, out)
    if args.command == "stop":
        return _stop(args.ref, args.all, out, err)
    if args.command == "read":
        return _read(args.ref, out, err)
    worker = records.find_open(args.ref)
    if worker is None:
        known = records.read_known(args.ref)
        if args.command == "close-worker" and known is not None:
            if known.unsaved and not args.no_save:
                print(
                    f"closed already, but not saved. To save: einherjar wrap-up {args.ref}",
                    file=err,
                )
                return 1
            print("closed already", file=out)
            _print_left(known.left, out)
            return 0
        print(f"no open worker has the session ref {args.ref}", file=err)
        return 1
    try:
        if args.command == "ask-user":
            turn = ask_keeper(worker, do="with_user", question=args.question)
        else:
            turn = ask_keeper(worker, do="close", save=not args.no_save)
    except link.NotReachable as exc:
        print(str(exc), file=err)
        return 1
    if turn.event == "done":
        return 0
    if turn.event == "closed":
        print("closed, not saved" if turn.answer.get("unsaved") else "closed", file=out)
        _print_left(turn.answer.get("left"), out)
        if turn.answer.get("report"):
            print(turn.answer["report"], file=out)
        return 0
    if turn.event == "question":
        print(describe(args.ref, turn), file=out)
        print("It stays open. Answer it, then close it again.", file=err)
        return 1
    if turn.event == "not_saved":
        print(f"it stays open, because it saved nothing: {turn.answer['text']}", file=err)
        return 1
    if turn.event == "not_pushed":
        print(f"it stays open, because its work is not all pushed: {turn.answer['text']}", file=err)
        return 1
    print(turn.answer.get("text", turn.event), file=err)
    return 1


def _print_left(left: str | None, out: TextIO) -> None:
    if left:
        print(f"left in its folder, by whomever: {left}", file=out)


def _read(ref: str, out: TextIO, err: TextIO) -> int:
    known = records.read_known(ref)
    try:
        page = write_page(ref, known.task if known else "")
    except NoTranscript as exc:
        print(str(exc), file=err)
        return 1
    print(page, file=out)
    webbrowser.open(page.as_uri())
    return 0


def _stop(ref: str | None, everyone: bool, out: TextIO, err: TextIO) -> int:
    if everyone == (ref is not None):
        print("name one worker, or --all", file=err)
        return 1
    workers = records.open_workers() if everyone else [records.find_open(ref)]
    if workers == [None]:
        print(f"no open worker has the session ref {ref}", file=err)
        return 1

    def stop(worker: OpenWorker) -> str | None:
        try:
            return ask_keeper(worker, do="stop").event
        except link.NotReachable as exc:
            return str(exc)

    failed = 0
    with ThreadPoolExecutor(max(len(workers), 1)) as pool:
        for worker, event in zip(workers, pool.map(stop, workers), strict=True):
            print(f"{worker.session_ref}  {event}  {worker.task}", file=out)
            failed += event not in ("interrupted", "idle", "ended")
    return 1 if failed else 0


def _describe_silence(worker: OpenWorker, now: float) -> str:
    silence = worker.silence(now)
    if not silence:
        return ""
    text = f"working, {silence}"
    calls = worker.unfinished
    if calls:
        text += f", unfinished: {', '.join(calls[:_LISTED_CALLS])}"
    if len(calls) > _LISTED_CALLS:
        text += f" and {len(calls) - _LISTED_CALLS} more"
    return text


def _list(as_json: bool, out: TextIO) -> int:
    now = time.time()
    opened = records.open_workers()
    refs = {worker.session_ref for worker in opened}
    closed = [
        worker
        for worker in records.known_workers()
        if worker.session_ref not in refs and now - worker.last_work < _LISTED_DAYS * 86400
    ]
    silent = {worker.session_ref: worker.silent_minutes(now) for worker in opened}
    workers = [*opened, *closed]
    sizes = temporary.sizes(worker.session_ref for worker in workers)
    rows = [
        {
            "session_ref": worker.session_ref,
            "agent": worker.agent,
            "platform": worker.platform,
            "state": getattr(worker, "state", "closed"),
            "kind": worker.kind,
            "task": worker.task,
            "folder": worker.folder,
            "saved": not worker.unsaved if worker.kind == "ask" else None,
            "idle_minutes": round((now - worker.last_work) / 60),
            "question": getattr(worker, "question", None),
            "left": worker.left or None,
            "is_joined": getattr(worker, "is_joined", False),
            "silent_minutes": silent.get(worker.session_ref),
            "unfinished": getattr(worker, "unfinished", None),
            "temp_bytes": sizes.get(worker.session_ref),
        }
        for worker in workers
    ]
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2), file=out)
        return 0
    if not rows:
        print("no workers in the last seven days", file=out)
    for worker, row in zip(workers, rows, strict=True):
        saved = {True: "saved", False: "NOT SAVED", None: "-"}[row["saved"]]
        print(
            f"{row['session_ref']}  {row['state']:<8}  {row['platform']:<8}  {row['kind']:<6}  "
            f"{saved:<9}  {row['idle_minutes']:>5} min  {records.title(worker)}  {row['folder']}",
            file=out,
        )
        if getattr(worker, "is_joined", False):
            print("    the user is talking to it", file=out)
        if row["silent_minutes"] is not None and (silence := _describe_silence(worker, now)):
            print(f"    {silence}", file=out)
        if row["question"]:
            asked = row["question"]
            more = f"  (and {asked['more']} more behind it)" if asked.get("more") else ""
            text = " ".join(asked["text"].split())
            print(f"    asks {asked.get('id', '')}: {text[:_SHORT]}{more}", file=out)
        if row["left"]:
            print(f"    left in its folder: {row['left']}", file=out)
        if (row["temp_bytes"] or 0) >= _MANY_BYTES:
            where = temporary.folder_of(worker.session_ref)
            print(f"    temporary files: {row['temp_bytes'] / 1e6:,.0f} MB in {where}", file=out)
    return 0
