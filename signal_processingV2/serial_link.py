"""
serial_link.py — shared serial transport for the ThermaTank rig.

Both `arduino_bridge.py` (live monitoring) and `data_logger.py` (labelled
recording) read from the ESP32 the same way, so the protocol, the reader
threads and the link statistics live here and are imported by both. One
definition, one place to fix a bug.

WHY BINARY
----------
The original scripts sent one ASCII line per sample. With five channels
("1234,1234,1234,1234,1234\\n") that is ~26 bytes. Serial 8N1 spends 10 bits
per byte, so at 115200 baud:

    115200 / 10 = 11,520 bytes/s
    11,520 / 26 = ~440 samples/s

against a 16,000 samples/s target — roughly 35x short. Raising the baud rate
alone does not rescue ASCII: 16 kHz x 26 bytes needs ~4.2 Mbit/s, and Python
cannot sustain 16,000 readline() calls per second regardless.

Binary with block framing costs 2 bytes per channel per sample and needs no
text parsing:

    16,000 x 5 x 2 = 160 kB/s  ->  ~1.6 Mbit/s on the wire  ->  2,000,000 baud

WIRE FORMAT (little-endian)
---------------------------
    Header (8 bytes):
        uint16 magic       0x55AA
        uint16 seq         block counter, wraps at 65536
        uint16 n_samples   samples in this block
        uint16 n_channels  channels per sample
    Payload:
        n_samples x n_channels x uint16, channel-interleaved
    Trailer:
        uint16 checksum    sum of payload uint16 values, mod 65536

The sequence number makes dropped blocks countable; the checksum makes
corruption detectable. Neither existed before, which meant lost samples
silently shifted everything after them in time — and a time shift is a
frequency error, which is the one thing this project cannot tolerate.

ASCII FALLBACK
--------------
`AsciiReader` keeps the original comma-separated line protocol so these tools
can run against the current firmware before it changes. Malformed lines are
COUNTED rather than silently skipped, so the fallback is useful for measuring
the bottleneck rather than arguing about it.
"""

from __future__ import annotations

import struct
import threading
import time
from queue import Queue

import numpy as np

__all__ = [
    "MAGIC",
    "HEADER_FMT",
    "HEADER_SIZE",
    "CHECKSUM_SIZE",
    "MAX_SAMPLES_PER_BLOCK",
    "LinkStats",
    "build_block",
    "verify_checksum",
    "binary_reader",
    "ascii_reader",
    "open_port",
    "start_reader",
]

MAGIC = 0x55AA
HEADER_FMT = "<HHHH"              # magic, seq, n_samples, n_channels
HEADER_SIZE = struct.calcsize(HEADER_FMT)
CHECKSUM_SIZE = 2
MAX_SAMPLES_PER_BLOCK = 4096      # sanity bound; rejects a corrupted length


# ---------------------------------------------------------------------------
# Link statistics
# ---------------------------------------------------------------------------

class LinkStats:
    """Counters describing the health of the serial link.

    Written by the reader thread, read by the main thread. The lock guards
    snapshots so a report never mixes values taken at two different moments.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.samples = 0
        self.blocks = 0
        self.dropped_blocks = 0
        self.dropped_samples = 0
        self.bad_checksum = 0
        self.resyncs = 0
        self.bad_lines = 0
        self.started = time.monotonic()

    def reset_clock(self) -> None:
        """Restart the elapsed-time baseline, e.g. after a warm-up period."""
        with self._lock:
            self.started = time.monotonic()

    def snapshot(self) -> dict:
        with self._lock:
            elapsed = max(time.monotonic() - self.started, 1e-9)
            return {
                "samples": self.samples,
                "blocks": self.blocks,
                "dropped_blocks": self.dropped_blocks,
                "dropped_samples": self.dropped_samples,
                "bad_checksum": self.bad_checksum,
                "resyncs": self.resyncs,
                "bad_lines": self.bad_lines,
                "elapsed": elapsed,
                "achieved_rate": self.samples / elapsed,
            }


# ---------------------------------------------------------------------------
# Framing — pure functions, testable without hardware
# ---------------------------------------------------------------------------

def build_block(seq: int, samples: np.ndarray) -> bytes:
    """Encode one block the way the firmware should. Used by the tests.

    Parameters
    ----------
    seq : int
        Block sequence number; wraps at 65536.
    samples : ndarray, shape (n_samples, n_channels), dtype uint16

    Returns
    -------
    bytes
    """
    arr = np.asarray(samples, dtype=np.uint16)
    if arr.ndim != 2:
        raise ValueError(f"samples must be 2-D (n_samples, n_channels), got {arr.shape}")
    n_samples, n_channels = arr.shape
    if not (1 <= n_samples <= MAX_SAMPLES_PER_BLOCK):
        raise ValueError(f"n_samples out of range: {n_samples}")
    if not (1 <= n_channels <= 16):
        raise ValueError(f"n_channels out of range: {n_channels}")

    payload = arr.tobytes()
    checksum = int(arr.sum(dtype=np.uint64) % 65536)
    header = struct.pack(HEADER_FMT, MAGIC, seq & 0xFFFF, n_samples, n_channels)
    return header + payload + struct.pack("<H", checksum)


def verify_checksum(payload: bytes, expected: int) -> bool:
    """Check a payload against its transmitted checksum."""
    values = np.frombuffer(payload, dtype="<u2")
    return int(values.sum(dtype=np.uint64) % 65536) == expected


# ---------------------------------------------------------------------------
# Reader threads
# ---------------------------------------------------------------------------

def binary_reader(
    ser,
    out_queue: Queue,
    stats: LinkStats,
    stop: threading.Event,
    n_channels: int,
) -> None:
    """Read binary blocks and push (n_samples, n_channels) uint16 arrays.

    Resynchronises on the magic word after corruption, so one bad byte costs
    a single block rather than the rest of the session.
    """
    buf = bytearray()
    expected_seq: int | None = None

    while not stop.is_set():
        chunk = ser.read(8192)
        if chunk:
            buf.extend(chunk)

        while True:
            idx = buf.find(b"\xAA\x55")
            if idx < 0:
                # Keep one trailing byte: the magic may straddle two reads.
                if len(buf) > 1:
                    del buf[:-1]
                break
            if idx > 0:
                del buf[:idx]
                with stats._lock:
                    stats.resyncs += 1

            if len(buf) < HEADER_SIZE:
                break

            _magic, seq, n_samp, n_ch = struct.unpack_from(HEADER_FMT, buf, 0)

            if not (1 <= n_samp <= MAX_SAMPLES_PER_BLOCK) or n_ch != n_channels:
                # Not a real header, or the firmware disagrees about channel
                # count. Either way, step past and resync.
                del buf[:2]
                with stats._lock:
                    stats.resyncs += 1
                continue

            payload_size = n_samp * n_ch * 2
            total = HEADER_SIZE + payload_size + CHECKSUM_SIZE
            if len(buf) < total:
                break

            payload = bytes(buf[HEADER_SIZE:HEADER_SIZE + payload_size])
            (checksum,) = struct.unpack_from("<H", buf, HEADER_SIZE + payload_size)

            if not verify_checksum(payload, checksum):
                with stats._lock:
                    stats.bad_checksum += 1
                    stats.resyncs += 1
                del buf[:2]
                continue

            if expected_seq is not None and seq != expected_seq:
                gap = (seq - expected_seq) & 0xFFFF
                with stats._lock:
                    stats.dropped_blocks += gap
                    stats.dropped_samples += gap * n_samp
            expected_seq = (seq + 1) & 0xFFFF

            block = np.frombuffer(payload, dtype="<u2").reshape(n_samp, n_ch)
            out_queue.put(block)
            with stats._lock:
                stats.samples += n_samp
                stats.blocks += 1

            del buf[:total]


def ascii_reader(
    ser,
    out_queue: Queue,
    stats: LinkStats,
    stop: threading.Event,
    n_channels: int,
    batch: int = 256,
) -> None:
    """Read the legacy comma-separated line protocol.

    Kept so these tools can run against the current firmware. Unlike the
    original, malformed lines are counted instead of vanishing: decoding uses
    errors='strict' so corrupted bytes raise rather than being quietly
    dropped mid-number.
    """
    pending: list[list[int]] = []

    while not stop.is_set():
        raw = ser.readline()
        if not raw:
            continue
        try:
            parts = raw.decode("utf-8", errors="strict").strip().split(",")
            if len(parts) != n_channels:
                raise ValueError("wrong field count")
            values = [int(float(p)) for p in parts]
        except (UnicodeDecodeError, ValueError):
            with stats._lock:
                stats.bad_lines += 1
            continue

        pending.append(values)
        with stats._lock:
            stats.samples += 1

        if len(pending) >= batch:
            out_queue.put(np.asarray(pending, dtype=np.uint16))
            pending.clear()

    if pending:
        out_queue.put(np.asarray(pending, dtype=np.uint16))


# ---------------------------------------------------------------------------
# Convenience
# ---------------------------------------------------------------------------

def open_port(port: str, baud: int, timeout: float = 0.1):
    """Open a serial port, raising a clear error if pyserial is missing."""
    try:
        import serial  # pyserial
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "pyserial is not installed.  pip install pyserial"
        ) from exc
    return serial.Serial(port, baud, timeout=timeout)


def start_reader(
    ser,
    fmt: str,
    n_channels: int,
    queue: Queue,
    stats: LinkStats,
    stop: threading.Event,
) -> threading.Thread:
    """Start the appropriate reader thread and return it."""
    if fmt == "binary":
        target, args = binary_reader, (ser, queue, stats, stop, n_channels)
    elif fmt == "ascii":
        target, args = ascii_reader, (ser, queue, stats, stop, n_channels)
    else:
        raise ValueError(f"unknown format {fmt!r}; expected 'binary' or 'ascii'")

    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread
