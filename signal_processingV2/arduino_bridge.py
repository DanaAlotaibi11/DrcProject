"""
arduino_bridge.py — live monitoring bridge for the ThermaTank rig.

Reads the sensor channels from the ESP32 and prints features as they arrive.
This is the tool for checking that the rig works — sensor contact, gain,
leak-vs-baseline separation — not for collecting the dataset. Use
`data_logger.py` for that: it records labels and writes the index.

The serial transport (binary framing, reader thread, drop and checksum
accounting, rate measurement) lives in `serial_link.py` and is shared with
the logger. See that file for why ASCII at 115200 baud cannot carry 16 kHz.

USAGE
-----
    # what rate is the current firmware actually achieving?
    python arduino_bridge.py --port COM3 --format ascii --duration 10

    # live features, binary firmware
    python arduino_bridge.py --port COM3 --live

    # quick capture for inspection (no labels — use data_logger for real runs)
    python arduino_bridge.py --port COM3 --duration 10 --out /tmp/peek.npz

Author: ThermaTank signal processing sub-team
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from collections import deque
from pathlib import Path
from queue import Empty, Queue

import numpy as np

try:
    from serial_link import LinkStats, open_port, start_reader
except ImportError:  # running as part of a package
    from .serial_link import LinkStats, open_port, start_reader  # type: ignore


DEFAULT_CHANNELS = ("mic1", "mic2", "mic3", "mic4", "vibration")
DEFAULT_SAMPLE_RATE = 16_000.0
DEFAULT_BAUD = 2_000_000


# ---------------------------------------------------------------------------

def monitor(
    port: str,
    baud: int,
    fmt: str,
    channels: tuple[str, ...],
    sample_rate: float,
    duration: float | None,
    live: bool,
    window_size: int,
    out_path: Path | None,
) -> int:
    """Stream from the port, printing status and optionally features."""
    n_channels = len(channels)

    try:
        ser = open_port(port, baud)
    except Exception as exc:
        print(f"ERROR: could not open {port} at {baud} baud: {exc}", file=sys.stderr)
        return 2

    stats = LinkStats()
    queue: Queue = Queue(maxsize=4096)
    stop = threading.Event()

    try:
        reader = start_reader(ser, fmt, n_channels, queue, stats, stop)
    except ValueError as exc:
        ser.close()
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    print(f"Reading {port} at {baud} baud, {fmt} format, {n_channels} channels.")
    print(f"Declared sample rate: {sample_rate:g} Hz.  Ctrl+C to stop.\n")

    collected: list[np.ndarray] = []
    window: deque = deque()
    window_count = 0
    t0 = time.monotonic()
    last_report = t0

    try:
        while True:
            if duration is not None and (time.monotonic() - t0) >= duration:
                break

            try:
                block = queue.get(timeout=0.2)
            except Empty:
                block = None

            if block is not None:
                if out_path is not None:
                    collected.append(block)
                if live:
                    window.append(block)
                    window_count += block.shape[0]
                    while window_count >= window_size:
                        chunk = np.concatenate(list(window), axis=0)
                        _emit(chunk[:window_size], channels, sample_rate)
                        remainder = chunk[window_size:]
                        window.clear()
                        window_count = remainder.shape[0]
                        if window_count:
                            window.append(remainder)

            now = time.monotonic()
            if now - last_report >= 1.0:
                _report(stats, sample_rate)
                last_report = now

    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        stop.set()
        reader.join(timeout=1.0)
        ser.close()

    snap = stats.snapshot()
    ratio = snap["achieved_rate"] / sample_rate if sample_rate else 0.0

    print("\n--- summary " + "-" * 48)
    print(f"  duration            {snap['elapsed']:.2f} s")
    print(f"  samples             {snap['samples']}")
    print(f"  achieved rate       {snap['achieved_rate']:.1f} Hz")
    print(f"  declared rate       {sample_rate:g} Hz")
    print(f"  ratio               {ratio:.3f}")
    if fmt == "binary":
        print(f"  dropped blocks      {snap['dropped_blocks']}"
              f"  ({snap['dropped_samples']} samples)")
        print(f"  bad checksums       {snap['bad_checksum']}")
        print(f"  resyncs             {snap['resyncs']}")
    else:
        print(f"  malformed lines     {snap['bad_lines']}")

    if not (0.95 <= ratio <= 1.05):
        factor = (1.0 / ratio) if ratio else float("inf")
        direction = "fewer" if ratio < 1 else "more"
        print(
            f"\n  WARNING: the link delivered {ratio:.1%} of the declared rate\n"
            f"  ({direction} samples than --sample-rate claims).  Frequencies\n"
            f"  computed from this data would be wrong by about {factor:.2f}x.\n"
            f"  Fix the rate before collecting."
        )

    if out_path is not None and collected:
        data = np.concatenate(collected, axis=0)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(
            out_path,
            fs=np.float64(sample_rate),
            achieved_fs=np.float64(snap["achieved_rate"]),
            n_samples=np.int64(data.shape[0]),
            channels=np.array(channels),
            **{name: data[:, i] for i, name in enumerate(channels)},
        )
        print(f"\n  saved {data.shape[0]} samples per channel to {out_path}")

    return 0


def _report(stats: LinkStats, declared: float) -> None:
    s = stats.snapshot()
    flag = "" if s["achieved_rate"] >= 0.95 * declared else "  <-- BELOW DECLARED RATE"
    print(
        f"\r  {s['samples']:>9} samples   {s['achieved_rate']:>8.1f} Hz"
        f"   dropped {s['dropped_samples']:<6}"
        f" bad {s['bad_checksum'] + s['bad_lines']:<5}{flag}",
        end="", flush=True,
    )


def _emit(chunk: np.ndarray, channels: tuple[str, ...], fs: float) -> None:
    """Print one window's features. Falls back to raw stats if the feature
    module is not importable, so the bridge is useful on its own."""
    try:
        try:
            from signal_processing import features as F  # type: ignore
        except ImportError:
            import features as F  # type: ignore
        have_features = True
    except ImportError:
        have_features = False

    parts = []
    for i, name in enumerate(channels):
        col = chunk[:, i].astype(float)
        if have_features:
            parts.append(f"{name} rms {F.rms(col):.0f}")
        else:
            parts.append(f"{name} rms {np.sqrt(np.mean(col ** 2)):.0f}")
    suffix = "" if have_features else "   (features module not found)"
    print("\n  [window] " + "  ".join(parts) + suffix)


# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Live monitoring bridge for the ThermaTank rig.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--port", required=True, help="e.g. COM3 or /dev/ttyUSB0")
    p.add_argument("--baud", type=int, default=DEFAULT_BAUD,
                   help=f"Default {DEFAULT_BAUD}.")
    p.add_argument("--format", choices=("binary", "ascii"), default="binary")
    p.add_argument("--sample-rate", type=float, default=DEFAULT_SAMPLE_RATE)
    p.add_argument("--channels", default=",".join(DEFAULT_CHANNELS))
    p.add_argument("--duration", type=float, default=None,
                   help="Seconds. Omit to run until Ctrl+C.")
    p.add_argument("--out", type=Path, default=None,
                   help="Write raw samples here. For quick inspection only — "
                        "use data_logger.py for dataset recordings.")
    p.add_argument("--live", action="store_true",
                   help="Print features per window.")
    p.add_argument("--window-size", type=int, default=1024,
                   help="Samples per feature window. Default 1024 (64 ms at 16 kHz).")

    args = p.parse_args(argv)

    channels = tuple(c.strip() for c in args.channels.split(",") if c.strip())
    if not channels:
        p.error("--channels must name at least one channel")
    if args.sample_rate <= 0:
        p.error("--sample-rate must be positive")
    if args.window_size < 2:
        p.error("--window-size must be at least 2")

    return monitor(
        port=args.port,
        baud=args.baud,
        fmt=args.format,
        channels=channels,
        sample_rate=args.sample_rate,
        duration=args.duration,
        live=args.live,
        window_size=args.window_size,
        out_path=args.out,
    )


if __name__ == "__main__":
    raise SystemExit(main())
