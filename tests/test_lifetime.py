"""The analyzer must notice when its parent (VS Code) is gone, quickly and without being fooled."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "server"))

from pymycelium import lifetime  # noqa: E402


def test_wait_for_exit_notices_a_finished_process():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5)"])
    t0 = time.perf_counter()
    how = lifetime.wait_for_exit(p.pid, poll_interval=0.1)
    p.wait()
    assert time.perf_counter() - t0 < 5
    assert how in ("handle", "pidfd", "poll")


def test_watch_parent_calls_back_once():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
    fired = threading.Event()
    lifetime.watch_parent(p.pid, fired.set, poll_interval=0.1)
    p.wait()                                    # reap it, as VS Code's own parent would
    assert fired.wait(5)


def test_worker_init_is_harmless_in_a_normal_process():
    lifetime.worker_init()                      # must not raise or exit


def test_contain_children_is_a_no_op_off_windows():
    if os.name != "nt":
        assert lifetime.contain_children() is False