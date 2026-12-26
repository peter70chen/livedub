"""The 16 GiB bound for the whole service (REVIEW-OPUS B1, H6).

MLX's own memory limit is only a guideline, so three layers work together:
1. Budget: nothing is admitted, loaded or computed unless its expected need still fits.
2. Watch: a thread reads the footprint every 50 ms. The first reading above the cap ends the worker;
   the relay starts a fresh one and the clients reconnect by themselves.
3. The kernel's lifetime maximum shows peaks that fall between two readings (see guard.py)."""
from __future__ import annotations

import threading
import time

GIB = 1024**3
CAP = 16 * GIB

# Growth measured on the M1 Max including the peak while loading, rounded up (docs/P0.md). The captions models are booked together: 1.6 of it is for ASR 1.7B over 0.6B.
MODEL = {"taiwan_f": 3.5, "taiwan_m": 3.5, "meijia": 0.2, "mt": 7.8, "mt_8bit": 9.6, "kokoro": 0.9, "qwen": 3.5}
STEP = {"caption": 0.5, "early": 0.5, "ahead": 0.5, "partial": 0.8, "speech": 0.8}      # working memory of one job


class OutOfBudget(Exception):
    pass


class Budget:
    def __init__(self, measure=lambda: 0, cap: int = CAP):
        self.measure, self.cap = measure, cap
        self._lock = threading.Lock()
        self._pending: dict[str, list] = {}      # model -> [bytes, footprint when loading began or None]

    def _outstanding(self, now: int, skip: str | None) -> float:
        return sum(max(0.0, need - (now - base if base is not None else 0))
                   for name, (need, base) in self._pending.items() if name != skip)

    def fits(self, gib: float, skip: str | None = None) -> bool:
        with self._lock:
            now = self.measure()
            return now + self._outstanding(now, skip) + gib * GIB <= self.cap

    def reserve(self, model: str, replaces: str | None = None) -> bool:
        """Books room for a model that will be loaded soon. Booking twice is the same booking."""
        gib = max(0.0, MODEL[model] - MODEL.get(replaces, 0.0))
        with self._lock:
            if model in self._pending:
                return True
            now = self.measure()
            if now + self._outstanding(now, None) + (gib + STEP["speech"]) * GIB > self.cap:
                return False
            self._pending[model] = [gib * GIB, None]
            return True

    def begin(self, model: str) -> None:
        """Called on the MLX thread just before loading, after whatever could be freed was freed."""
        with self._lock:
            now, need = self.measure(), MODEL[model] * GIB
            if now + self._outstanding(now, model) + need > self.cap:
                self._pending.pop(model, None)
                raise OutOfBudget(model)
            self._pending[model] = [need, now]

    def done(self, model: str) -> None:
        with self._lock:
            self._pending.pop(model, None)


class Watch:
    """Independent of the event loop and of the MLX thread, both of which can be busy."""
    PERIOD = 0.05

    def __init__(self, budget: Budget, exceeded):
        self.budget, self.exceeded, self.highest = budget, exceeded, 0
        self.stopped = threading.Event()

    def check(self) -> bool:
        now = self.budget.measure()
        self.highest = max(self.highest, now)
        if now > self.budget.cap:
            self.exceeded(now)
            return False
        return True

    def start(self) -> None:
        threading.Thread(target=self._run, name="memory", daemon=True).start()

    def _run(self) -> None:
        while not self.stopped.is_set() and self.check():
            time.sleep(self.PERIOD)
