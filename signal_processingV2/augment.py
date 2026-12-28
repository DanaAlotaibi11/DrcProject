"""
augment.py - synthetic training data built from YOUR real recordings.

Nothing is invented from scratch. Each synthetic window is a mix of real
one-second windows:

  leak + noise   = a quiet leak window  + a noise window scaled to 0.2-2x the leak level -> LEAK
  noise variant  = a noise window x random gain (+ quiet background)     -> label NO-LEAK
  gain variant   = any window x random gain 0.7-1.3                      -> same label

RULE (from README_NEW.md): augmentation is applied to TRAINING data only,
after the split. train.py calls this inside every cross-validation fold,
using only that fold's training recordings, so the recording under test
never leaks into its own training set. Nothing is written to dataset/.
"""
import numpy as np


def _centre(w):
    w = w.astype(float)
    return w - w.mean(axis=0)


def make_synthetic(raw, y, cond, n_out, rng, n_len):
    """raw: list of (n, 4) uint16 windows (training fold only).
    Returns list of (n_len, 4) float windows and their labels."""
    leak_q = [i for i in range(len(raw)) if y[i] == 1 and cond[i] == "quiet"]
    noise = [i for i in range(len(raw)) if y[i] == 0 and cond[i] != "quiet"]
    quiet = [i for i in range(len(raw)) if y[i] == 0 and cond[i] == "quiet"]
    out, lab = [], []
    if not leak_q or not noise:
        return out, lab
    for k in range(n_out):
        kind = k % 3
        if kind == 0:            # leak + noise -> leak
            a = _centre(raw[rng.choice(leak_q)][:n_len])
            b = _centre(raw[rng.choice(noise)][:n_len])
            # Scale the noise RELATIVE to the leak (noise-to-leak ratio 0.2-2),
            # so the leak stays physically present in a window labelled LEAK.
            ratio = rng.uniform(0.2, 2.0) * (a.std() / (b.std() + 1e-9))
            out.append(a * rng.uniform(0.8, 1.2) + b * ratio); lab.append(1)
        elif kind == 1:          # noise (+ quiet background) -> no leak
            b = _centre(raw[rng.choice(noise)][:n_len]) * rng.uniform(0.2, 1.5)
            if quiet:
                b = b + _centre(raw[rng.choice(quiet)][:n_len])
            out.append(b); lab.append(0)
        else:                    # gain variant of a real window
            i = rng.integers(len(raw))
            out.append(_centre(raw[i][:n_len]) * rng.uniform(0.7, 1.3)); lab.append(int(y[i]))
    return out, lab
