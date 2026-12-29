"""The connection between a keeper and the programs of this user.

One request and one answer for each connection. The answer can take as long as the worker does.
Messages are JSON bytes: ``send`` and ``recv`` of ``multiprocessing`` would unpickle what arrives.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
from collections.abc import Callable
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


class Server:
    def __init__(
        self, keeper: str, key: str, handle: Callable[[Request], tuple[Answer, Callable]]
    ) -> None:
        """``handle`` gives the answer, and what to do when it could not be delivered."""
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


def call(keeper: str, key: str, request: Request) -> Answer:
    """Send one request and wait for its answer."""
    try:
        with Client(address_of(keeper), authkey=key.encode()) as connection:
            connection.send_bytes(json.dumps(request, ensure_ascii=False).encode("utf-8"))
            answer = json.loads(connection.recv_bytes())
            with suppress(OSError):
                connection.send_bytes(b"{}")
            return answer
    except (OSError, EOFError, AuthenticationError) as exc:
        raise NotReachable(f"the worker's keeper does not answer: {exc}") from exc
