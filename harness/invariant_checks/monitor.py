"""Periodic database invariant sampler safe to run beside API traffic."""
import threading
import time

from django.db import close_old_connections

from invariant_checks.database import check_database_invariants


class InvariantMonitor:
    def __init__(self, interval_seconds=30):
        self.interval_seconds = interval_seconds
        self.samples = []
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="inventory-invariant-monitor", daemon=True)

    def start(self):
        self.thread.start()

    def _run(self):
        while not self.stop_event.wait(self.interval_seconds):
            close_old_connections()
            try:
                result = check_database_invariants()
                result["observed_at_monotonic"] = time.monotonic()
                self.samples.append(result)
            except Exception as exc:  # preserve failures as evidence for report
                self.samples.append({"status": "FAIL", "error": repr(exc)})
            finally:
                close_old_connections()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=max(5, self.interval_seconds + 1))
        return self.samples
