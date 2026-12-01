"""
data_logger.py — records one labelled experiment for the ThermaTank dataset.

Replaces the earlier CSV logger. What changed and why:

  1. THE FULL LABEL SET. The old version recorded only `normal` / `leak` /
     `noise`. The collection design needs flow rate, water level and session
     too: without them a 5 mL/min leak at quarter-full is indistinguishable
     from a 50 mL/min leak at full, which means no detection-limit curve, no
     check of level generalisation, and no session-wise train/test split.
     Flow rate is recorded before each run. `--flow-rate-after` exists but is
     optional and never prompted for: head pressure falls as the tank drains,
     so if a recording ever looks odd, a closing measurement is what would
     tell you how far the rate drifted during it.

  2. BINARY TRANSPORT. ASCII at 115200 baud delivers roughly 440 samples/s
     with five channels, against a 16,000 target. See serial_link.py for the
     arithmetic. `--format ascii` is kept so this can measure the current
     firmware before it changes.

  3. AN INDEX FILE. Every recording appends one row to `index.csv`: the log
     sheet, written automatically instead of by hand.

  4. .NPZ INSTEAD OF CSV. A 60 s recording at 16 kHz x 5 channels is 4.8
     million samples. As CSV with the label and trial ID repeated on every
     row that is tens of megabytes per run and slow to load; compressed .npz
     is far smaller and loads as arrays directly.

  5. SAFE INTERRUPTION. The old version left a partial CSV with no metadata
     when interrupted, which looks exactly like a valid recording. Here an
     interrupted run is either discarded or written with
     `"complete": false` — never left ambiguous.

  6. DROP ACCOUNTING. Dropped blocks are counted via sequence numbers and
     stored in the metadata. A dropped sample shifts everything after it in
     time, and a time shift is a frequency error.

USAGE
-----
    # check the link before collecting anything
    python data_logger.py --port COM3 --check-rate --duration 10

    # a leak recording
    python data_logger.py --port COM3 --session S01 --trial N01 \\
        --label leak --rig valve --flow-rate-before 18.4 \\
        --water-level half --duration 30 \\
        --notes "AC on, building quiet"

    # a matched baseline, same session, valve shut
    python data_logger.py --port COM3 --session S01 --trial N02 \\
        --label normal --water-level half --duration 30

Author: ThermaTank signal processing sub-team
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue

import numpy as np

try:
    from serial_link import LinkStats, open_port, start_reader
except ImportError:  # running as part of a package
    from .serial_link import LinkStats, open_port, start_reader  # type: ignore


# ---------------------------------------------------------------------------
# Rig configuration
# ---------------------------------------------------------------------------

DEFAULT_CHANNELS = ("mic1", "mic2", "mic3", "mic4", "vibration")
DEFAULT_SAMPLE_RATE = 16_000.0
DEFAULT_BAUD = 2_000_000

LABELS = ("leak", "normal", "noise")
RIGS = ("valve", "iv", "none")

INDEX_COLUMNS = [
    "filename", "session", "trial", "label", "rig",
    "flow_rate_before_ml_min", "flow_rate_after_ml_min",
    "water_level", "drop_height_cm",
    "declared_fs_hz", "achieved_fs_hz", "rate_ratio",
    "duration_s", "n_samples", "dropped_samples", "bad_blocks",
    "complete", "started_utc", "sensor_positions", "notes",
]


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

def record(
    port: str,
    baud: int,
    fmt: str,
    channels: tuple[str, ...],
    sample_rate: float,
    duration: float,
    out_dir: Path,
    meta: dict,
    check_rate_only: bool,
) -> int:
    """Record one trial. Returns a process exit code."""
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

    # Discard the first moment: the port has usually buffered stale bytes, and
    # the ESP32 may still be settling. Counting those would flatter the rate.
    warmup = min(0.5, duration / 10.0)
    time.sleep(warmup)
    while not queue.empty():
        queue.get_nowait()
    stats.reset_clock()

    label = meta.get("label", "?")
    print(f"Recording '{label}' for {duration:g} s at {sample_rate:g} Hz "
          f"({fmt}, {baud} baud, {n_channels} channels).")
    print("Ctrl+C to abort.\n")

    collected: list[np.ndarray] = []
    complete = False
    t0 = time.monotonic()
    last_report = t0

    try:
        while True:
            elapsed = time.monotonic() - t0
            if elapsed >= duration:
                complete = True
                break

            try:
                block = queue.get(timeout=0.2)
            except Empty:
                block = None

            if block is not None and not check_rate_only:
                collected.append(block)

            now = time.monotonic()
            if now - last_report >= 1.0:
                _report(stats, sample_rate, elapsed, duration)
                last_report = now

    except KeyboardInterrupt:
        print("\n\nInterrupted.")
    finally:
        stop.set()
        reader.join(timeout=1.0)
        # Drain anything the reader handed over on its way out.
        while not queue.empty():
            blk = queue.get_nowait()
            if not check_rate_only:
                collected.append(blk)
        ser.close()

    snap = stats.snapshot()
    ratio = snap["achieved_rate"] / sample_rate if sample_rate else 0.0
    _summary(snap, sample_rate, ratio, fmt)

    if check_rate_only:
        return 0 if ratio >= 0.95 else 1

    if not collected:
        print("\nNo samples received — nothing saved.")
        return 1

    if not complete:
        # An aborted run must never look like a finished one.
        keep = _ask_yes_no(
            "\nRecording was interrupted. Save it anyway, marked incomplete?"
        )
        if not keep:
            print("Discarded.")
            return 1

    data = np.concatenate(collected, axis=0)

    path = _save(out_dir, data, channels, sample_rate, snap, ratio,
                 duration, complete, meta)
    print(f"\nSaved {data.shape[0]} samples per channel to {path}")

    _append_index(out_dir, path, channels, sample_rate, snap, ratio,
                  duration, complete, meta, data.shape[0])
    print(f"Index updated: {out_dir / 'index.csv'}")

    return 0 if complete else 1


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def _stem(meta: dict) -> str:
    """Filename stem: session, trial and label, so files sort usefully."""
    return f"{meta['session']}_{meta['trial']}_{meta['label']}"


def _save(out_dir, data, channels, sample_rate, snap, ratio,
          duration, complete, meta) -> Path:
    """Write the .npz and its sidecar .json. Never overwrites."""
    folder = out_dir / meta["label"]
    folder.mkdir(parents=True, exist_ok=True)
    stem = _stem(meta)
    path = folder / f"{stem}.npz"
    if path.exists():
        raise FileExistsError(
            f"{path} already exists — pick a different --trial rather than "
            "overwriting a recording."
        )

    arrays = {name: data[:, i] for i, name in enumerate(channels)}
    np.savez_compressed(
        path,
        fs=np.float64(sample_rate),
        achieved_fs=np.float64(snap["achieved_rate"]),
        n_samples=np.int64(data.shape[0]),
        channels=np.array(channels),
        **arrays,
    )

    meta_out = dict(meta)
    meta_out.update({
        "channels": list(channels),
        "declared_fs_hz": sample_rate,
        "achieved_fs_hz": snap["achieved_rate"],
        "rate_ratio": ratio,
        "requested_duration_s": duration,
        "actual_duration_s": snap["elapsed"],
        "n_samples_per_channel": int(data.shape[0]),
        "dropped_blocks": snap["dropped_blocks"],
        "dropped_samples": snap["dropped_samples"],
        "bad_checksum_blocks": snap["bad_checksum"],
        "malformed_lines": snap["bad_lines"],
        "resyncs": snap["resyncs"],
        "complete": complete,
        "data_file": path.name,
    })
    (folder / f"{stem}.json").write_text(json.dumps(meta_out, indent=2))
    return path


def _append_index(out_dir, path, channels, sample_rate, snap, ratio,
                  duration, complete, meta, n_samples) -> None:
    """Append one row to index.csv — the log sheet, written automatically."""
    index_path = out_dir / "index.csv"
    is_new = not index_path.exists()
    row = {
        "filename": str(path.relative_to(out_dir)),
        "session": meta.get("session", ""),
        "trial": meta.get("trial", ""),
        "label": meta.get("label", ""),
        "rig": meta.get("rig", ""),
        "flow_rate_before_ml_min": meta.get("flow_rate_before_ml_min", ""),
        "flow_rate_after_ml_min": meta.get("flow_rate_after_ml_min", ""),
        "water_level": meta.get("water_level", ""),
        "drop_height_cm": meta.get("drop_height_cm", ""),
        "declared_fs_hz": sample_rate,
        "achieved_fs_hz": round(snap["achieved_rate"], 1),
        "rate_ratio": round(ratio, 4),
        "duration_s": round(snap["elapsed"], 2),
        "n_samples": n_samples,
        "dropped_samples": snap["dropped_samples"],
        "bad_blocks": snap["bad_checksum"],
        "complete": complete,
        "started_utc": meta.get("started_utc", ""),
        "sensor_positions": meta.get("sensor_positions", ""),
        "notes": meta.get("notes", ""),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    with index_path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=INDEX_COLUMNS)
        if is_new:
            writer.writeheader()
        writer.writerow(row)


# ---------------------------------------------------------------------------
# Console helpers
# ---------------------------------------------------------------------------

def _report(stats: LinkStats, declared: float, elapsed: float, duration: float) -> None:
    s = stats.snapshot()
    flag = "" if s["achieved_rate"] >= 0.95 * declared else "  <-- BELOW DECLARED RATE"
    print(
        f"\r  {elapsed:5.1f}/{duration:.0f} s   {s['samples']:>9} samples"
        f"   {s['achieved_rate']:>8.1f} Hz   dropped {s['dropped_samples']:<6}"
        f"{flag}",
        end="", flush=True,
    )


def _summary(snap: dict, declared: float, ratio: float, fmt: str) -> None:
    print("\n\n--- link summary " + "-" * 42)
    print(f"  elapsed             {snap['elapsed']:.2f} s")
    print(f"  samples             {snap['samples']}")
    print(f"  achieved rate       {snap['achieved_rate']:.1f} Hz")
    print(f"  declared rate       {declared:g} Hz")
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


def _ask_yes_no(question: str) -> bool:
    if sys.stdin is None or not sys.stdin.isatty():
        return False          # unattended: never keep an ambiguous file
    try:
        return input(f"{question} [y/N] ").strip().lower().startswith("y")
    except (EOFError, KeyboardInterrupt):
        return False


def _ask_float(question: str):
    try:
        text = input(question).strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        print("  not a number — skipped")
        return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Record one labelled trial for the ThermaTank dataset.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    link = p.add_argument_group("link")
    link.add_argument("--port", required=True, help="e.g. COM3 or /dev/ttyUSB0")
    link.add_argument("--baud", type=int, default=DEFAULT_BAUD,
                      help=f"Default {DEFAULT_BAUD}. 115200 is far too slow for "
                           "16 kHz x 5 channels — see serial_link.py.")
    link.add_argument("--format", choices=("binary", "ascii"), default="binary",
                      help="'ascii' is the legacy line protocol, for measuring "
                           "the current firmware.")
    link.add_argument("--sample-rate", type=float, default=DEFAULT_SAMPLE_RATE,
                      help=f"Rate the firmware is configured for. "
                           f"Default {DEFAULT_SAMPLE_RATE:g}.")
    link.add_argument("--channels", default=",".join(DEFAULT_CHANNELS),
                      help="Comma-separated channel names, in wire order.")

    exp = p.add_argument_group("experiment labels")
    exp.add_argument("--session", help="Recording session, e.g. S01. One per day.")
    exp.add_argument("--trial", help="Trial ID within the session, e.g. N01.")
    exp.add_argument("--label", choices=LABELS, help="Class of this recording.")
    exp.add_argument("--rig", choices=RIGS, default="none",
                     help="Which leak rig produced it. 'none' for baselines.")
    exp.add_argument("--flow-rate-before", type=float, default=None,
                     help="Measured flow rate before the recording, mL/min.")
    exp.add_argument("--flow-rate-after", type=float, default=None,
                     help="Optional. Measured flow rate after the recording, "
                          "mL/min. Left blank unless you choose to record it.")
    exp.add_argument("--water-level", default="",
                     help="e.g. full, two-thirds, one-third.")
    exp.add_argument("--drop-height-cm", type=float, default=None,
                     help="Valve or drip outlet height above the landing point.")
    exp.add_argument("--sensor-positions", default="",
                     help="Short note, e.g. 'mics at corners, piezo P2'. "
                          "Change this and it is a new session.")
    exp.add_argument("--notes", default="",
                     help="Ambient conditions: AC, people, time of day.")

    out = p.add_argument_group("output")
    out.add_argument("--duration", type=float, default=30.0,
                     help="Seconds to record. Default 30.")
    out.add_argument("--output-dir", type=Path, default=Path("dataset/raw"))
    out.add_argument("--check-rate", action="store_true",
                     help="Measure the achieved sample rate and exit without "
                          "saving. Run this before a collection session.")

    args = p.parse_args(argv)

    channels = tuple(c.strip() for c in args.channels.split(",") if c.strip())
    if len(channels) < 1:
        p.error("--channels must name at least one channel")
    if args.duration <= 0:
        p.error("--duration must be positive")
    if args.sample_rate <= 0:
        p.error("--sample-rate must be positive")

    if not args.check_rate:
        missing = [n for n in ("session", "trial", "label")
                   if getattr(args, n) in (None, "")]
        if missing:
            p.error("required for a real recording: "
                    + ", ".join("--" + m for m in missing))
        if args.label == "leak" and args.flow_rate_before is None:
            p.error("--flow-rate-before is required for a leak recording; "
                    "without it the recording cannot be placed on the "
                    "detection curve")

    meta = {
        "session": args.session or "",
        "trial": args.trial or "",
        "label": args.label or "ratecheck",
        "rig": args.rig,
        "flow_rate_before_ml_min": args.flow_rate_before,
        "flow_rate_after_ml_min": args.flow_rate_after,
        "water_level": args.water_level,
        "drop_height_cm": args.drop_height_cm,
        "sensor_positions": args.sensor_positions,
        "notes": args.notes,
        "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "port": args.port,
        "baud": args.baud,
        "wire_format": args.format,
    }

    return record(
        port=args.port,
        baud=args.baud,
        fmt=args.format,
        channels=channels,
        sample_rate=args.sample_rate,
        duration=args.duration,
        out_dir=args.output_dir,
        meta=meta,
        check_rate_only=args.check_rate,
    )


if __name__ == "__main__":
    raise SystemExit(main())
