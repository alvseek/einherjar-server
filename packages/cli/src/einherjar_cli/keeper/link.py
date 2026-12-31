"""The connection between a keeper and the programs of this user.

One request and one answer for each connection. The answer can take as long as the worker does.
Messages are JSON bytes: ``send`` and ``recv`` of ``multiprocessing`` would unpickle what arrives.
"""

from __future__ import annotations

import json
import os
import queue
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import suppress
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client, Listener
from pathlib import Path

Request = dict
Answer = dict


class NotReachable(RuntimeError):
    """No keeper answers there."""


def address_of(keeper: str) -> str:
    if sys.platform == "win32":
        return rf"\\.\pipe\einherjar-{keeper}"
    return str(_socket_dir() / f"{keeper}.sock")


def _socket_dir() -> Path:
    """A private folder with a short name: the path of a socket holds about 100 characters."""
    folder = Path(f"/tmp/einherjar-{os.getuid()}")
    folder.mkdir(mode=0o700, exist_ok=True)
    status = folder.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid():
        raise NotReachable(f"{folder} belongs to somebody else")
    folder.chmod(0o700)
    return folder


class Line:
    """A connection that stays open, with messages both ways as they come.

    Each side reads on one thread, which also closes the connection: closing it under a thread that
    reads would leave that one hanging. So the side that has finished says so with ``END``, and the
    other one closes.
    """

    END = {"kind": "end"}

    def __init__(self, connection) -> None:
        self._connection = connection
        self._out: queue.Queue[dict | None] = queue.Queue()
        self._writer = threading.Thread(target=self._write, daemon=True)
        self._writer.start()

    def send(self, message: dict) -> None:
        """Never waits, and never fails: a lost connection shows in what is read."""
        self._out.put(message)

    def _write(self) -> None:
        with suppress(OSError, ValueError):
            while (message := self._out.get()) is not None:
                text = json.dumps(message, ensure_ascii=False)
                self._connection.send_bytes(text.encode("utf-8", errors="replace"))

    def receive(self, seconds: float) -> dict | None:
        """One message. ``None``: none came in time, or the connection is lost."""
        try:
            return (
                json.loads(self._connection.recv_bytes())
                if self._connection.poll(seconds)
                else None
            )
        except (EOFError, OSError, ValueError):
            return None

    def __iter__(self) -> Iterator[dict]:
        while True:
            try:
                message = json.loads(self._connection.recv_bytes())
            except (EOFError, OSError, ValueError):
                return
            if message == self.END:
                return
            yield message

    def close(self) -> None:
        self._out.put(None)
        self._writer.join(1)
        with suppress(OSError):
            self._connection.close()


class Server:
    def __init__(
        self,
        keeper: str,
        key: str,
        handle: Callable[[Request], tuple[Answer, Callable]],
        talk: Callable[[Line, tuple[str, ...]], None] | None = None,
    ) -> None:
        """``handle`` gives the answer, and what to do when it could not be delivered.

        ``talk`` gets the connection of a request to join, until it is over, and what the program
        that joins can do.
        """
        self._talk = talk
        self._address = address_of(keeper)
        self._key = key.encode()
        self._handle = handle
        self._closed = False
        self._answering: set[threading.Thread] = set()
        self._listener = Listener(self._address, backlog=8, authkey=self._key)

    def serve(self) -> None:
        while not self._closed:
            try:
                connection = self._listener.accept()
            except (AuthenticationError, EOFError, OSError):
                continue  # A wrong key, or a caller that left at once.
            thread = threading.Thread(target=self._answer, args=(connection,), daemon=True)
            self._answering = {each for each in self._answering if each.is_alive()} | {thread}
            thread.start()

    def finish(self, seconds: float = 5) -> None:
        """Stop, after everybody who still waits has got their answer."""
        for thread in list(self._answering):
            thread.join(seconds)
        self.close()

    def _answer(self, connection) -> None:
        with connection:
            try:
                request = json.loads(connection.recv_bytes())
            except (EOFError, OSError, ValueError):
                return
            if request.get("do") == "join" and self._talk is not None:
                line = Line(connection)
                try:
                    self._talk(line, tuple(request.get("can") or ()))
                finally:
                    line.close()
                return
            answer, undelivered = self._handle(request)
            try:
                connection.send_bytes(json.dumps(answer, ensure_ascii=False).encode("utf-8"))
                # The caller says that it has it: a write into a pipe succeeds without a reader.
                connection.recv_bytes()
            except (EOFError, OSError):
                undelivered()

    def close(self) -> None:
        self._closed = True
        with suppress(OSError, EOFError, AuthenticationError):
            Client(self._address, authkey=self._key).close()  # Wakes ``accept``.
        with suppress(OSError):
            self._listener.close()
        if os.name != "nt":
            with suppress(OSError):
                os.unlink(self._address)


def connect(keeper: str, key: str):
    """The only way to a keeper."""
    try:
        return Client(address_of(keeper), authkey=key.encode())
    except (OSError, EOFError, AuthenticationError) as exc:
        raise NotReachable(f"the worker's keeper does not answer: {exc}") from exc


def call(keeper: str, key: str, request: Request) -> Answer:
    """Send one request and wait for its answer."""
    try:
        with connect(keeper, key) as connection:
            connection.send_bytes(json.dumps(request, ensure_ascii=False).encode("utf-8"))
            answer = json.loads(connection.recv_bytes())
            with suppress(OSError):
                connection.send_bytes(b"{}")
            return answer
    except (OSError, EOFError, AuthenticationError) as exc:
        raise NotReachable(f"the worker's keeper does not answer: {exc}") from exc
