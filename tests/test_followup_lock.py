"""`store.exclusive`: one process at a time runs a read-then-append follow-up step (identity, estimates)."""

from __future__ import annotations

import subprocess
import sys
import time

from aptfinder.store import connect, exclusive, init_db


def test_second_process_waits_for_the_first(tmp_path):
    db = tmp_path / "a.db"
    init_db(connect(db))
    holder = subprocess.Popen([sys.executable, "-c", (
        "import sys, time; from aptfinder.store import connect, exclusive\n"
        f"c = connect({str(db)!r})\n"
        "with exclusive(c, 'followup'):\n    print('held', flush=True); time.sleep(1.0)\n")],
        stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "held"
    t = time.monotonic()
    with exclusive(connect(db), "followup"):
        waited = time.monotonic() - t
    holder.wait()
    assert waited > 0.5


def test_reentrant_in_one_thread_and_no_lock_in_memory(tmp_path):
    c = connect(tmp_path / "b.db")
    with exclusive(c, "followup"):
        with exclusive(c, "followup"):  # after_steps -> identity.run
            pass
    with exclusive(connect(":memory:"), "followup"):
        pass
