"""The pending buffer: a row that could not reach the registry, kept until it can.

A registry failure never stops a consult. The intended row is appended here and replayed on the
next successful call; the service upserts on the natural key, so replaying one twice is a refresh,
not a duplicate.

The flush is written for a second process appending while it runs: it re-reads after sending and
keeps anything that arrived during the flush, rather than rewriting the file from a stale read and
dropping it.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Callable

from einherjar_cli.state.paths import pending_file


class PendingCorruptError(RuntimeError):
    """A buffered line is not JSON. Named with its line so it can be inspected, never skipped."""


class PendingBuffer:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path or pending_file()

    @property
    def path(self) -> Path:
        return self._path

    def append(self, record: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")

    def read(self) -> list[dict]:
        if not self._path.is_file():
            return []
        records: list[dict] = []
        for number, line in enumerate(self._path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise PendingCorruptError(
                    f"{self._path}:{number} is not valid JSON ({exc.msg}); "
                    "the buffer was left untouched."
                ) from exc
        return records

    def replace(self, records: list[dict]) -> None:
        """Write the remaining records atomically."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not records:
            self._path.unlink(missing_ok=True)
            return
        body = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(body, encoding="utf-8", newline="\n")
        tmp.replace(self._path)

    async def flush(self, send: Callable[[dict], object]) -> int:
        """Send every buffered row, keep the failures, and preserve anything appended meanwhile.

        ``send`` may be sync or async; the buffer awaits a coroutine and calls a plain callable.
        """
        records = self.read()
        remaining: list[dict] = []
        tried = 0
        try:
            for record in records:
                try:
                    result = send(record)
                    if inspect.isawaitable(result):
                        await result
                except Exception:  # noqa: BLE001 - a failed send is buffered, not fatal
                    remaining.append(record)
                tried += 1
        finally:
            # Also when the caller's time is up: what was sent must not be sent again and again,
            # or a slow registry would never get past the first rows.
            remaining += records[tried:]
            # A second process may have appended while we were sending. Re-read and keep the tail;
            # rewriting from the first read would silently drop it.
            current = self.read()
            self.replace(remaining + current[len(records) :])
        return len(records) - len(remaining)
