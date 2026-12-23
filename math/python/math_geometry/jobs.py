"""Background geometry runner with a result cache.

One analyze request carries a history document; besides its own window, the
caller may ask for up to 60 earlier window ends (``end - k*step``). Those are
queued here and computed by a single daemon worker thread, each under the
Math service's heavy-route slot pool, so background work never takes more
than one of those slots. Results are cached per
``(symbol, window_end, params)`` together with the SHA-256 of the exact
window input; a later request with different input for the same key is
recomputed, never answered from the stale entry.

Everything here is RESEARCH_DIAGNOSTIC; nothing feeds trading decisions.
"""
from __future__ import annotations

import threading
from collections import OrderedDict, deque

from .analysis import analyze_window, input_digest, params_key, window_input

MAX_CACHE = 2048
MAX_QUEUE = 512
SLOT_WAIT_SECONDS = 1.0


class GeometryJobs:
    def __init__(self, slots=None, max_cache=MAX_CACHE, max_queue=MAX_QUEUE, compute=analyze_window):
        self._slots = slots            # callable -> semaphore, resolved per task
        self._compute = compute
        self._max_cache = max_cache
        self._max_queue = max_queue
        self._cache = OrderedDict()    # key -> (input_sha256, result)
        self._queue = deque()
        self._pending = set()
        self._lock = threading.Lock()
        self._wake = threading.Condition(self._lock)
        self._thread = None
        self.computed = 0
        self.dropped = 0

    # -- cache ---------------------------------------------------------------
    def _store(self, key, digest, result):
        with self._lock:
            self._cache[key] = (digest, result)
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_cache:
                self._cache.popitem(last=False)

    def lookup(self, symbol, params, end_ms, digest=None):
        key = (symbol, end_ms, params_key(params))
        with self._lock:
            hit = self._cache.get(key)
            if hit is None or (digest is not None and hit[0] != digest):
                return None
            self._cache.move_to_end(key)
            return hit[1]

    def state(self, symbol, params, end_ms):
        key = (symbol, end_ms, params_key(params))
        with self._lock:
            if key in self._cache:
                return "READY"
            return "PENDING" if key in self._pending else "MISSING"

    def available(self, symbol, params, limit=512):
        pk = params_key(params)
        with self._lock:
            ends = sorted(k[1] for k in self._cache if k[0] == symbol and k[2] == pk)
        return ends[-limit:]

    def pending(self):
        with self._lock:
            return len(self._pending)

    # -- foreground ----------------------------------------------------------
    def analyze(self, prepared, end_ms, params):
        """Cached result for one window, computing it in the caller's thread."""
        inputs = window_input(prepared, end_ms, params["window"])
        digest = input_digest(inputs)
        hit = self.lookup(prepared["symbol"], params, end_ms, digest)
        if hit is not None:
            return hit, True
        result = self._compute(inputs, params)
        self._store((prepared["symbol"], end_ms, params_key(params)), digest, result)
        return result, False

    # -- background ----------------------------------------------------------
    def submit(self, prepared, end_ms, params, windows, step_minutes):
        """Queue up to ``windows`` earlier window ends; returns counts."""
        queued = skipped = 0
        scheduled = []
        for k in range(1, windows + 1):
            end = end_ms - k * step_minutes * 60_000
            if end - (params["window"] - 1) * 60_000 < prepared["start_ms"]:
                break
            inputs = window_input(prepared, end, params["window"])
            digest = input_digest(inputs)
            key = (prepared["symbol"], end, params_key(params))
            with self._lock:
                hit = self._cache.get(key)
                if (hit is not None and hit[0] == digest) or key in self._pending:
                    skipped += 1
                    continue
                if len(self._queue) >= self._max_queue:
                    self.dropped += 1
                    skipped += 1
                    continue
                self._queue.append((key, digest, inputs, params))
                self._pending.add(key)
                queued += 1
                scheduled.append(end)
                self._wake.notify()
        if queued:
            self._ensure_worker()
        return {"queued": queued, "skipped": skipped, "windows": scheduled, "pending": self.pending()}

    def _ensure_worker(self):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="math-geometry-jobs", daemon=True)
                self._thread.start()

    def _run(self):
        while True:
            with self._lock:
                while not self._queue:
                    self._wake.wait()
                key, digest, inputs, params = self._queue.popleft()
            slot = self._slots() if self._slots is not None else None
            try:
                if slot is not None:
                    while not slot.acquire(timeout=SLOT_WAIT_SECONDS):
                        pass
                try:
                    result = self._compute(inputs, params)
                    self._store(key, digest, result)
                    self.computed += 1
                except Exception:  # a bad window must not stop the worker
                    pass
                finally:
                    if slot is not None:
                        slot.release()
            finally:
                with self._lock:
                    self._pending.discard(key)

    def drain(self, timeout=30.0):
        """Test helper: wait until the queue is empty."""
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not self._queue and not self._pending:
                    return True
            time.sleep(0.01)
        return False
