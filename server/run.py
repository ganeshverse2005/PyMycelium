"""Start PyMycelium:  python run.py [--host 127.0.0.1] [--port 8000]"""
from __future__ import annotations

import argparse
import multiprocessing
import os
import webbrowser


def _alive(pid: int) -> bool:
    """Is process `pid` still running? When in doubt, answer yes: wrongly exiting would kill the
    analyzer under VS Code, while wrongly staying alive only delays cleanup."""
    if os.name == "nt":
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        handle = k32.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            # 87 = ERROR_INVALID_PARAMETER: no process with that id, so VS Code really is gone.
            # Anything else (e.g. access denied by a security policy) proves nothing: keep running.
            return ctypes.get_last_error() != 87
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
                return True
            return code.value == 259                           # STILL_ACTIVE
        finally:
            k32.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description="PyMycelium — Python code map")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    import threading

    import uvicorn
    from pymycelium.app import app

    parent = int(os.environ.get("PYVIZ_PARENT_PID", "0") or 0)
    if parent:
        # Started by the VS Code extension: exit as soon as VS Code's process is gone, even after a
        # crash. (Polling the PID, never reading stdin: on Windows a pending stdin read blocks every
        # worker process that inherits the pipe.)
        def watchdog() -> None:
            import time
            while _alive(parent):
                time.sleep(2)
            try:
                from pymycelium.analysis.pipeline import shutdown_pool
                shutdown_pool()                      # don't leave parser workers behind
            except Exception:
                pass
            os._exit(0)
        threading.Thread(target=watchdog, daemon=True).start()

    if not args.no_browser:
        webbrowser.open(f"http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    multiprocessing.freeze_support()     # Windows: process-pool workers use spawn
    main()
