"""Windows desktop and process operations for the local tray."""

from __future__ import annotations

import base64
import ctypes
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

from einherjar_cli.parent_warming import _take_lock
from einherjar_cli.state.paths import config_dir

_HELPER_LOCK = "helper.lock"
_LAUNCH_RETRY_SECONDS = 4


def _kernel():
    return ctypes.WinDLL("kernel32", use_last_error=True)


def desktop_session() -> int | None:
    session = wintypes.DWORD()
    get_session = _kernel().ProcessIdToSessionId
    get_session.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    get_session.restype = wintypes.BOOL
    if get_session(os.getpid(), ctypes.byref(session)) and session.value:
        return session.value
    return None


def process_birth(pid: int) -> int | None:
    """Return a live process's creation time, in Windows FILETIME units."""
    kernel = _kernel()
    open_process = kernel.OpenProcess
    open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_process.restype = wintypes.HANDLE
    handle = open_process(0x100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
    if not handle:
        return None

    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    try:
        wait = kernel.WaitForSingleObject
        wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        wait.restype = wintypes.DWORD
        if wait(handle, 0) != 258:  # WAIT_TIMEOUT: the process has not exited.
            return None
        get_times = kernel.GetProcessTimes
        get_times.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
        get_times.restype = wintypes.BOOL
        times = [wintypes.FILETIME() for _ in range(4)]
        if get_times(handle, *(ctypes.byref(value) for value in times)):
            return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return None
    finally:
        close(handle)


def shell_available() -> bool:
    get_shell_window = ctypes.WinDLL("user32", use_last_error=True).GetShellWindow
    get_shell_window.argtypes = ()
    get_shell_window.restype = wintypes.HWND
    return bool(get_shell_window())


def _in_job() -> bool:
    kernel = _kernel()
    current = kernel.GetCurrentProcess
    current.argtypes = ()
    current.restype = wintypes.HANDLE
    in_job = kernel.IsProcessInJob
    in_job.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    in_job.restype = wintypes.BOOL
    result = wintypes.BOOL()
    if not in_job(current(), None, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    return bool(result.value)


@contextmanager
def _file_lock(path: Path):
    with path.open("a+b") as handle:
        yield _take_lock(handle)


def claim_helper(root: Path):
    """The helper holds this lock until its tray window has been removed."""
    return _file_lock(root / _HELPER_LOCK)


def _explorer_command(executable: Path, args: list[str], root: Path) -> list[str]:
    def literal(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    app = literal(str(executable))
    arguments = literal(subprocess.list2cmdline(args))
    directory = literal(str(root))
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$shell = New-Object -ComObject Shell.Application; "
        "$hwnd = 0; $desktop = $shell.Windows().FindWindowSW(0, 0, 8, [ref]$hwnd, 1); "
        f"$desktop.Document.Application.ShellExecute({app}, {arguments}, "
        f"{directory}, 'open', 0)"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    powershell = system / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return [str(powershell), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]


def launch_hidden(module: str, args: list[str], root: Path) -> bool:
    """Start one of this package's modules as a background program that outlives its caller."""
    executable = Path(sys.executable).with_name("pythonw.exe")
    if not executable.is_file():
        return False
    arguments = ["-I", "-m", module, *args]
    if _in_job():
        # A directly spawned child can die with the invoking tool's Windows job.
        command = _explorer_command(executable, arguments, root)
    else:
        command = [str(executable), *arguments]
    subprocess.Popen(
        command,
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return True


def ensure_helper(root: Path, icon: str = "workers") -> None:
    if not shell_available():
        return
    with _file_lock(root / "launch.lock") as launcher:
        if not launcher:
            return
        with claim_helper(root) as available:
            if not available:
                return

        # The launcher returns before the helper can claim its lock. Coalesce
        # concurrent launches, while letting active waits retry a failed start.
        attempted = root / "last-launch"
        now = time.monotonic()
        try:
            age = now - float(attempted.read_text(encoding="ascii"))
        except (OSError, ValueError):
            age = -1.0
        if not 0 <= age < _LAUNCH_RETRY_SECONDS and launch_hidden(
            "einherjar_cli.tray", [str(root), icon, str(config_dir())], root
        ):
            attempted.write_text(str(now), encoding="ascii")
