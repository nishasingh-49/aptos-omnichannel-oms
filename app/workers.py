"""Background loops. Every replica runs both; correctness comes from the CAS guards, not leader election."""
import logging
import threading

from . import inventory

log = logging.getLogger("workers")


class Workers:
    def __init__(self, db, checkout, cfg, clock):
        self.db, self.checkout, self.cfg, self.clock = db, checkout, cfg, clock
        self.stop = threading.Event()

    def start(self):
        for name, fn, ms in (("sweeper", lambda: inventory.expire_due(self.db, self.clock), self.cfg.sweep_interval_ms),
                             ("recovery", self.checkout.recover_once, self.cfg.recover_interval_ms)):
            threading.Thread(target=self._loop, args=(name, fn, ms / 1000.0), daemon=True, name=name).start()

    def _loop(self, name, fn, interval):
        while not self.stop.wait(interval):
            try:
                fn()
            except Exception:                    # keep the loop alive; the next tick retries
                log.exception("%s tick failed", name)
