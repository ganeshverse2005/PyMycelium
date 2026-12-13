"""Start PyMycelium:  python run.py [--host 127.0.0.1] [--port 8000]"""
from __future__ import annotations

import argparse
import multiprocessing
import webbrowser


def main() -> None:
    ap = argparse.ArgumentParser(description="PyMycelium — Python code map")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    import os
    import sys
    import threading

    import uvicorn
    from pymycelium.app import app

    if os.environ.get("PYVIZ_EXIT_ON_STDIN_EOF") == "1":
        # The VS Code extension keeps our stdin open. If VS Code exits *or crashes*, the pipe
        # closes, read() returns EOF, and we shut down instead of lingering in Task Manager.
        def watchdog() -> None:
            try:
                while sys.stdin.buffer.read(1024):
                    pass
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
