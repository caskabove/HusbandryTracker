"""Closes and reopens Claude Desktop on this computer, for the Account page's restart button (see
CONTEXT.md: Connect Your AI Assistant; ADR 0070).

Claude Desktop reads its connections only when it starts, and closing its window just hides it in the
system tray. So it's asked to exit through Windows' Restart Manager, the way an installer asks an app
to close: it shuts down properly, and is never killed. Only Claude Desktop's own programs are
touched; Claude Code's claude.exe lives somewhere else and is left alone.
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

CLOSE_TIMEOUT_SECONDS = 15
OPEN_TIMEOUT_SECONDS = 15
# The Microsoft Store build: ...\WindowsApps\Claude_<version>_<arch>__<publisher>\app\Claude.exe
_STORE_EXE = re.compile(r"\\WindowsApps\\(Claude)_[^\\]*__([a-z0-9]+)\\", re.IGNORECASE)
_CLASSIC_EXE = re.compile(r"\\AppData\\Local\\AnthropicClaude\\", re.IGNORECASE)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x2


class RestartError(Exception):
    """Claude Desktop couldn't be closed or reopened; the message says which."""


class _ProcessEntry(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


class _UniqueProcess(ctypes.Structure):
    _fields_ = [("dwProcessId", wintypes.DWORD), ("ProcessStartTime", wintypes.FILETIME)]


def _kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)]
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                             ctypes.POINTER(wintypes.DWORD)]
    k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    return k


def _session(k, pid: int) -> int | None:
    session = wintypes.DWORD()
    return session.value if k.ProcessIdToSessionId(pid, ctypes.byref(session)) else None


def _claude_processes() -> list[tuple[int, int, str]]:
    """(pid, parent pid, exe) of every claude.exe in this Windows login."""
    if sys.platform != "win32":
        return []
    k = _kernel32()
    snapshot = k.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snapshot in (None, wintypes.HANDLE(-1).value):
        return []
    found, mine = [], _session(k, os.getpid())
    entry = _ProcessEntry()
    entry.dwSize = ctypes.sizeof(entry)
    try:
        more = k.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            pid = entry.th32ProcessID
            if entry.szExeFile.lower() == "claude.exe" and _session(k, pid) == mine:
                handle = k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if handle:
                    size = wintypes.DWORD(32768)
                    path = ctypes.create_unicode_buffer(size.value)
                    if k.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                        found.append((pid, entry.th32ParentProcessID, path.value))
                    k.CloseHandle(handle)
            more = k.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        k.CloseHandle(snapshot)
    return found


def _desktop_processes() -> list[tuple[int, int, str]]:
    return [p for p in _claude_processes() if _STORE_EXE.search(p[2]) or _CLASSIC_EXE.search(p[2])]


def _main_processes() -> list[tuple[int, str]]:
    """The app itself, without the helper processes it started."""
    processes = _desktop_processes()
    pids = {pid for pid, _, _ in processes}
    return [(pid, exe) for pid, parent, exe in processes if parent not in pids]


def is_running() -> bool:
    return bool(_desktop_processes())


def _wait(until, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not until():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.25)
    return True


def _ask_to_exit(pids: list[int]) -> None:
    k, rm = _kernel32(), ctypes.WinDLL("rstrtmgr")
    apps = (_UniqueProcess * len(pids))()
    for i, pid in enumerate(pids):
        handle = k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            continue  # already gone
        times = [wintypes.FILETIME() for _ in range(4)]
        k.GetProcessTimes(handle, *[ctypes.byref(t) for t in times])
        k.CloseHandle(handle)
        apps[i] = _UniqueProcess(pid, times[0])
    session, key = wintypes.DWORD(), ctypes.create_unicode_buffer(33)
    if rm.RmStartSession(ctypes.byref(session), 0, key):
        raise RestartError("Windows couldn't ask Claude Desktop to close.")
    try:
        # No force flag: an app that says it can't close now is left running.
        if rm.RmRegisterResources(session, 0, None, len(pids), apps, 0, None) or rm.RmShutdown(session, 0, None):
            raise RestartError("Claude Desktop didn't close.")
    finally:
        rm.RmEndSession(session)


def close() -> str | None:
    """Ask Claude Desktop to exit and wait until it has. Returns its exe, for open_again(), or None if
    it wasn't running."""
    main = _main_processes()
    if not main:
        return None
    _ask_to_exit([pid for pid, _ in main])
    if not _wait(lambda: not is_running(), CLOSE_TIMEOUT_SECONDS):
        raise RestartError("Claude Desktop didn't close.")
    return main[0][1]


def launch_command(exe: str) -> list[str]:
    """How to start it. A Store app can't be started by its exe, only by its app id."""
    store = _STORE_EXE.search(exe)
    if store:
        return ["explorer.exe", f"shell:AppsFolder\\{store.group(1)}_{store.group(2)}!Claude"]
    return [str(Path(exe))]


def open_again(exe: str) -> None:
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(launch_command(exe), creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise RestartError("Claude Desktop closed but didn't open again. Open it from the Start menu.") from exc
    if not _wait(is_running, OPEN_TIMEOUT_SECONDS):
        raise RestartError("Claude Desktop closed but didn't open again. Open it from the Start menu.")
