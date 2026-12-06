"""The unit's gating commands, run off the tick.

A product check can take minutes (the reference run's measured Lighthouse five times),
and the tick holds the daemon lock, so a gating run inside it would stall every run and
every operation that takes the lock. The tick starts a run on a thread and leaves the
unit in checking. Later ticks ask again without waiting, and apply the verdict once it is
on disk.

A run writes into a private folder and moves it into place as the session's check folder
only when its verdict is written, so a half-written receipt is never evidence. After a
daemon restart no thread is running and no verdict is on disk, so the run starts again.
"""

import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from ..common import read_json, write_json
from .mechanical import run_gating

VERDICT = "verdict.json"

# One unit's full test suite drove the load average to 20 to 40 on a 12-thread laptop,
# and two at once timed out tests that pass alone. Gating runs share this machine-wide
# limit across every run the daemon drives, and a unit past it waits in checking.
SLOTS = threading.BoundedSemaphore(max(1, int(os.environ.get("SPRINGER_GATING_CONCURRENCY") or 1)))


class GatingRuns:
    def __init__(self, env=None):
        # A callable read at each run, so a secret set since the daemon started is used.
        self.env = env
        self._threads = {}
        self._lock = threading.Lock()

    def poll(self, key, commands, session_dir, cwd, baseline=None, changed=None):
        """None while the run is going (starting it when nothing is), else the verdict:
        an empty string when every command passed, or the defect detail."""
        found = read_json(Path(session_dir) / "check" / VERDICT)
        if isinstance(found, dict) and "problem" in found:
            return found["problem"] or ""
        with self._lock:
            thread = self._threads.get(key)
            if thread and thread.is_alive():
                return None
            if not SLOTS.acquire(blocking=False):
                return None
            thread = threading.Thread(target=self._slotted, name=f"gating-{key}", daemon=True,
                                      args=(list(commands), Path(session_dir), Path(cwd), baseline, changed))
            self._threads[key] = thread
            try:
                thread.start()
            except Exception:
                SLOTS.release()
                raise
        return None

    @staticmethod
    def warnings(session_dir):
        """What a finished gating run passed with but a person should see."""
        found = read_json(Path(session_dir) / "check" / VERDICT)
        return list(found.get("warnings") or []) if isinstance(found, dict) else []

    @staticmethod
    def reruns(session_dir):
        """The test commands that failed only outside the change and passed on a rerun."""
        found = read_json(Path(session_dir) / "check" / VERDICT)
        return list(found.get("reruns") or []) if isinstance(found, dict) else []

    def running(self, key):
        thread = self._threads.get(key)
        return bool(thread and thread.is_alive())

    def _slotted(self, *args):
        try:
            self._run(*args)
        finally:
            SLOTS.release()

    def _run(self, commands, session_dir, cwd, baseline=None, changed=None):
        partial = session_dir / f".check-{uuid.uuid4().hex}"
        warnings, reruns = [], []
        try:
            problem = run_gating(commands, partial, cwd, warnings, baseline, changed, reruns,
                                 env=self.env() if self.env else None)
        except Exception as exc:  # noqa: BLE001, a crashed run is a verdict, never a hang
            problem = f"the gating run failed: {exc}"
        write_json(partial / VERDICT, {"problem": problem, "warnings": warnings, "reruns": reruns, "at": time.time()})
        final = session_dir / "check"
        shutil.rmtree(final, ignore_errors=True)
        os.replace(partial, final)
