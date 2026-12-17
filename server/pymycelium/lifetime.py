"""Process lifetime: make sure the analyzer and its parser workers never outlive VS Code.

Two layers, so that one failing does not leave orphans behind:

1. The kernel enforces it (works even if the server hangs or crashes):
   * Windows: the server puts itself in a job object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE.
     Parser workers it starts join the same job automatically. When the server process ends for
     any reason, its job handle is closed and Windows terminates every process still in the job.
   * Linux: each parser worker asks for SIGTERM when its parent dies (PR_SET_PDEATHSIG).

2. The server watches VS Code and exits cleanly when it is gone:
   * Windows: one SYNCHRONIZE handle to VS Code's process, waited on by a thread. A handle names
     one exact process, so PID reuse and exit code 259 ("STILL_ACTIVE") cannot fool it.
   * Linux 5.3+: a pidfd, which becomes readable when that exact process exits.
   * Anywhere else: polling every 2 s, as in 1.0.2.

Nothing here reads stdin: a pending read on an inherited pipe is what hung 1.0.0 on Windows.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from typing import Callable

_job_handle = None            # kept for the life of the process; closing it kills the job


# ---------------------------------------------------------------------------- layer 1: kernel
def contain_children() -> bool:
    """Windows: put this process (and so every child it starts) in a kill-on-close job.
    Returns True if the job is in place. Safe to call more than once."""
    global _job_handle
    if os.name != "nt" or _job_handle is not None:
        return _job_handle is not None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.GetCurrentProcess.restype = wintypes.HANDLE

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("Read", "Write", "Other", "ReadB", "WriteB", "OtherB")]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        JobObjectExtendedLimitInformation = 9
        job = k32.CreateJobObjectW(None, None)              # no security attributes: NOT inheritable
        if not job:
            return False
        info = EXTENDED()
        info.Basic.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                           ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return False
        # Fails if we are already in a job that forbids nesting (rare since Windows 8): then we
        # simply rely on layer 2.
        if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            k32.CloseHandle(job)
            return False
        _job_handle = job
        return True
    except Exception:
        return False


def worker_init() -> None:
    """Runs in every parser worker. Linux: die with the parent instead of becoming an orphan."""
    if sys.platform.startswith("linux"):
        try:
            import ctypes
            import signal
            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl(1, int(signal.SIGTERM))              # PR_SET_PDEATHSIG = 1
            if os.getppid() == 1:                           # parent already gone before prctl ran
                os._exit(0)
        except Exception:
            pass


# ---------------------------------------------------------------------------- layer 2: watching
def _alive_by_pid(pid: int) -> bool:
    """Fallback check by PID. When in doubt, answer yes (exiting wrongly would kill the analyzer)."""
    if os.name == "nt":
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        handle = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() != 87             # 87: no such process
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
                return True
            return code.value == 259                          # STILL_ACTIVE
        finally:
            k32.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)                                       # note: also true for a zombie
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


_original_ppid = os.getppid()


def _wait_windows(pid: int) -> bool:
    """Block until process `pid` exits. Returns False if it could not be watched this way."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    SYNCHRONIZE, INFINITE, WAIT_OBJECT_0 = 0x00100000, 0xFFFFFFFF, 0
    h = k32.OpenProcess(SYNCHRONIZE, False, pid)     # opened once, while VS Code surely is alive
    if not h:
        return False
    try:
        return k32.WaitForSingleObject(h, INFINITE) == WAIT_OBJECT_0
    finally:
        k32.CloseHandle(h)


def _wait_pidfd(pid: int) -> bool:
    import select
    open_ = getattr(os, "pidfd_open", None)
    if open_ is None:
        return False
    try:
        fd = open_(pid)
    except OSError:
        return False
    try:
        select.select([fd], [], [])                  # readable == that exact process has exited
        return True
    finally:
        os.close(fd)


def _poll(pid: int, interval: float) -> None:
    parent_watch = pid == _original_ppid
    while True:
        if parent_watch and os.name != "nt" and os.getppid() != pid:
            return                                   # re-parented: the parent is gone (zombie-proof)
        if not _alive_by_pid(pid):
            return
        time.sleep(interval)


def wait_for_exit(pid: int, poll_interval: float = 2.0) -> str:
    """Block until `pid` has exited. Returns the method used (for logs and tests)."""
    if os.name == "nt":
        if _wait_windows(pid):
            return "handle"
    elif _wait_pidfd(pid):
        return "pidfd"
    _poll(pid, poll_interval)
    return "poll"


def watch_parent(pid: int, on_exit: Callable[[], None], poll_interval: float = 2.0) -> threading.Thread:
    """Start a daemon thread that calls `on_exit` once process `pid` has exited."""
    def run() -> None:
        wait_for_exit(pid, poll_interval)
        on_exit()
    t = threading.Thread(target=run, name="pymycelium-parent-watch", daemon=True)
    t.start()
    return t