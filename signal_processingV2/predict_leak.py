"""
predict_leak.py - mini leak detector.

Uses the model saved by train.py (model.npz) to tell you whether a NEW case
is a leak or not. After recording new cases, run `python train.py` again so
the model learns from them.

  Live from the board (close any Serial Monitor first):
      python predict_leak.py --port COM4 --duration 10

  On a saved recording:
      python predict_leak.py --file dataset/raw/leak/S01_L07_leak.npz

Nothing is saved and the dataset is not changed. Needs only numpy (+ pyserial
for live mode). Uses the same features as train.py.
"""
import argparse
import sys
import threading
import time
from queue import Empty, Queue

import numpy as np

from pathlib import Path

from train import MICS, WIN_S, features

MODEL_FILE = Path(__file__).parent / "model.npz"
LIVE_WINDOWS = 5


def train():
    """Load the model saved by train.py (run `python train.py` first)."""
    if not MODEL_FILE.exists():
        sys.exit("model.npz not found - run:  python train.py")
    m = dict(np.load(MODEL_FILE))
    kind = str(m["kind"])
    print(f"Loaded {kind.upper()} model from {MODEL_FILE.name} "
          f"(re-run train.py after adding recordings).")
    return m


def prob_of(window, fs, m):
    """window: (n_samples, 4) array -> leak probability for that second."""
    bands = [tuple(b) for b in m["bands"]]
    x = (features(window, fs, bands) - m["mu"]) / m["sd"]
    if str(m["kind"]) == "logreg":
        return float(1 / (1 + np.exp(-(x @ m["w"] + m["b"]))))
    ps = []
    for i in range(int(m["n"])):
        h = np.tanh(x @ m[f"W1_{i}"] + m[f"b1_{i}"])
        ps.append(1 / (1 + np.exp(-(h @ m[f"W2_{i}"] + m[f"b2_{i}"][0]))))
    return float(np.mean(ps))


def show(sec, p):
    bar = "#" * int(p * 20)
    tag = "LEAK" if p >= 0.5 else "ok"
    print(f"  second {sec:2d}:  p(leak)={p:.2f}  {bar:<20s} {tag}")


def verdict(probs):
    m = float(np.mean(probs))
    share = float(np.mean(np.array(probs) >= 0.5))
    print("\n" + "=" * 50)
    if m >= 0.5:
        print(f"  RESULT:  LEAK DETECTED   (mean p={m:.2f}, {share:.0%} of seconds)")
    else:
        print(f"  RESULT:  NO LEAK         (mean p={m:.2f}, {share:.0%} of seconds flagged)")
    print("=" * 50)
    print("Preliminary model: trained on one session only.")


def run_file(path, model):
    d = np.load(path)
    fs = float(d["achieved_fs"])
    data = np.stack([d[m] for m in MICS], axis=1)
    n = int(WIN_S * fs)
    probs = []
    for k, s in enumerate(range(int(fs), len(data) - n + 1, n), start=1):
        p = prob_of(data[s:s + n], fs, model); probs.append(p); show(k, p)
    if probs:
        verdict(probs)
    else:
        print("Recording does not contain a complete analysis window.")


def run_live(port, baud, duration, model):
    from serial_link import LinkStats, open_port, start_reader
    ser = open_port(port, baud)
    q, stats, stop = Queue(maxsize=4096), LinkStats(), threading.Event()
    reader = start_reader(ser, "binary", len(MICS), q, stats, stop)
    time.sleep(1.0)                      # board restarts when the port opens
    while not q.empty():
        q.get_nowait()
    print(f"\nListening on {port} for {duration:g} s ... make the new case now.\n")
    buf, probs, t0 = [], [], time.monotonic()
    fs = 8000.0
    try:
        while time.monotonic() - t0 < duration:
            try:
                buf.append(q.get(timeout=0.2))
            except Empty:
                continue
            data = np.concatenate(buf)
            n = int(WIN_S * fs)
            while len(data) >= n:
                p = prob_of(data[:n], fs, model)
                probs.append(p)
                if len(probs) < LIVE_WINDOWS:
                    print(f"[WARMUP] {len(probs)}/{LIVE_WINDOWS} windows received")
                else:
                    recent = float(np.mean(probs[-LIVE_WINDOWS:]))
                    status = "LEAK" if recent >= 0.5 else "NO LEAK"
                    print(f"[LIVE] window {len(probs)} | last {LIVE_WINDOWS} windows: {recent:.2f} | {status}")
                data = data[n:]
            buf = [data] if len(data) else []
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        stop.set(); reader.join(timeout=1.0); ser.close()
    if not probs:
        print("No complete audio windows received. Check the port and Serial Monitor.")
    elif len(probs) < LIVE_WINDOWS:
        print(f"Not enough audio for a live decision (need {LIVE_WINDOWS} windows).")
    else:
        print("\n--- SESSION SUMMARY: all complete windows ---")
        verdict(probs)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port"); ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--duration", type=float, default=10)
    ap.add_argument("--file")
    a = ap.parse_args()
    if not a.port and not a.file:
        ap.error("give --port COM4 (live) or --file path.npz")
    model = train()
    run_file(a.file, model) if a.file else run_live(a.port, a.baud, a.duration, model)
