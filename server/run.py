"""Start PyMycelium:  python run.py [--host 127.0.0.1] [--port 8000]"""
from __future__ import annotations

import argparse
import multiprocessing
import os
import socket
import threading
import time
import webbrowser


def main() -> None:
    ap = argparse.ArgumentParser(description="PyMycelium — Python code map")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    import uvicorn
    from pymycelium import lifetime
    from pymycelium.app import app

    parent = int(os.environ.get("PYVIZ_PARENT_PID", "0") or 0)
    if parent:
        # Started by the VS Code extension.
        # Layer 1: on Windows, a kill-on-close job takes our parser workers down with us.
        lifetime.contain_children()

        # Layer 2: exit cleanly as soon as VS Code's process is gone (handle / pidfd / polling).
        def on_parent_exit() -> None:
            try:
                from pymycelium.analysis.pipeline import shutdown_pool
                shutdown_pool()                      # don't leave parser workers behind
            except Exception:
                pass
            os._exit(0)
        lifetime.watch_parent(parent, on_parent_exit)

    if not args.no_browser:
        # Open the browser only once the server is really listening (no "connection refused").
        def open_when_ready() -> None:
            for _ in range(100):
                try:
                    with socket.create_connection((args.host, args.port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.1)
            webbrowser.open(f"http://{args.host}:{args.port}")
        threading.Thread(target=open_when_ready, daemon=True).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    multiprocessing.freeze_support()     # Windows: process-pool workers use spawn
    main()