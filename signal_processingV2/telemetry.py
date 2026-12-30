"""Calibrated display values and a bounded, non-blocking cloud publisher."""

from datetime import datetime, timezone
from queue import Empty, Full, Queue
from threading import Event, Thread

import numpy as np


def channel_rms(window):
    samples = np.asarray(window, dtype=np.float64)
    centered = samples - samples.mean(axis=0)
    return np.sqrt(np.mean(centered ** 2, axis=0))


def percent_change(rms, baseline):
    if baseline is None:
        return (None,) * 4
    return tuple((np.asarray(rms) / baseline - 1.0) * 100.0)


class Publisher:
    def __init__(self, send, warn=print):
        self.send, self.warn = send, warn
        self.queue = Queue(maxsize=16)
        self.stop = Event()
        self.worker = Thread(target=self._run, daemon=True)
        self.worker.start()

    def publish(self, status, readings):
        record = dict(status=status, readings=readings,
                      created_at=datetime.now(timezone.utc).isoformat())
        try:
            self.queue.put_nowait(record)
        except Full:
            # Preserve the newest status if the network falls behind.
            try:
                self.queue.get_nowait()
            except Empty:
                pass
            self.queue.put_nowait(record)
            self.warn("Cloud queue full; discarded an older update.")

    def _run(self):
        while not self.stop.is_set() or not self.queue.empty():
            try:
                record = self.queue.get(timeout=0.2)
            except Empty:
                continue
            try:
                self.send(**record)
            except Exception as error:
                # Some client exceptions include request details. Do not log them.
                self.warn(f"Supabase update failed ({type(error).__name__}); detection continues.")

    def close(self):
        self.stop.set()
        self.worker.join(timeout=3)
        if self.worker.is_alive():
            self.warn("Cloud delivery did not finish before shutdown.")
