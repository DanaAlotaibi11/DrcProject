"""
quick_test.py - preliminary leak / no-leak test on the recordings collected so far.

NOT a final result. All recordings come from ONE session (S01), so this uses
leave-one-RECORDING-out cross-validation: every 1-second window of a recording
is classified by a model trained only on the OTHER recordings. That is honest
within a session, but it does not test a new day/setup. Report it as
"preliminary, single session".

Needs only numpy.   Run:  python quick_test.py
"""
import csv
from pathlib import Path
import numpy as np

RAW = Path(__file__).parent / "dataset" / "raw"
MICS = ["mic1", "mic2", "mic3", "mic4"]
BANDS = [(100, 300), (300, 500), (500, 1000), (1000, 1500),
         (1500, 2000), (2000, 3000), (3000, 4000)]
WIN_S = 1.0          # window length, seconds
SKIP_S = 1.0         # skip the first second (board start-up)

# Recordings left out, and why
EXCLUDE = {
    "T01": "tap test on the mics, not a real condition",
    "L01": "box filled after ~8 s, rest of recording is silent",
    "L02": "box filled after ~8 s, rest of recording is silent",
    "L05": "plate filled after ~6 s, rest of recording is silent",
    "N03": "residual drips in first ~6 s",
    "L10": "first ~5 s heavily clipped",
}


def window_features(x, fs):
    """Per-window features for one mic: log band energies (level) and
    band shares (shape, independent of loudness)."""
    x = x.astype(float) - x.mean()
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    f = np.fft.rfftfreq(len(x), 1 / fs)
    e = np.array([spec[(f >= a) & (f < b)].sum() for a, b in BANDS]) + 1e-9
    level = np.log10(e)                 # how loud in each band
    shape = np.log10(e / e.sum())       # how the energy is distributed
    return level, shape


def load():
    rows = list(csv.DictReader(open(RAW / "index.csv", encoding="utf-8")))
    X_lvl, X_shp, y, rec, cond = [], [], [], [], []
    used = []
    for r in rows:
        t = r["trial"]
        if t in EXCLUDE or r["label"] not in ("leak", "normal", "noise"):
            continue
        d = np.load(RAW / r["filename"].replace("\\", "/"))
        fs = float(d["achieved_fs"])
        n = int(WIN_S * fs)
        start = int(SKIP_S * fs)
        L = len(d[MICS[0]])
        notes = r["notes"].lower()
        c = "high noise" if "noise high" in notes or r["label"] == "noise" and "high" in notes else \
            "low noise" if "noise low" in notes else \
            "noise" if r["label"] == "noise" else "quiet"
        for s in range(start, L - n + 1, n):
            lv, sh = zip(*(window_features(d[m][s:s + n], fs) for m in MICS))
            X_lvl.append(np.concatenate(lv)); X_shp.append(np.concatenate(sh))
            y.append(1 if r["label"] == "leak" else 0); rec.append(t); cond.append(c)
        used.append((t, r["label"], c))
    return (np.array(X_lvl), np.array(X_shp), np.array(y), np.array(rec),
            np.array(cond), used)


def fit_logreg(X, y, l2=1.0, iters=3000, lr=0.1):
    w = np.zeros(X.shape[1]); b = 0.0
    pos = y.mean(); sw = np.where(y == 1, 0.5 / pos, 0.5 / (1 - pos))  # balance classes
    for _ in range(iters):
        p = 1 / (1 + np.exp(-(X @ w + b)))
        g = (p - y) * sw
        w -= lr * (X.T @ g / len(y) + l2 * w / len(y)); b -= lr * g.mean()
    return w, b


def loro(X, y, rec):
    """Leave-one-recording-out: returns probability for every window."""
    prob = np.zeros(len(y))
    for t in np.unique(rec):
        te = rec == t; tr = ~te
        mu, sd = X[tr].mean(0), X[tr].std(0) + 1e-9
        w, b = fit_logreg((X[tr] - mu) / sd, y[tr])
        prob[te] = 1 / (1 + np.exp(-(((X[te] - mu) / sd) @ w + b)))
    return prob


def report(name, prob, y, rec, cond):
    pred = (prob >= 0.5).astype(int)
    print(f"\n=== {name} ===")
    print(f"windows: {len(y)}   window accuracy: {100 * (pred == y).mean():.1f}%")
    tp = ((pred == 1) & (y == 1)).sum(); fn = ((pred == 0) & (y == 1)).sum()
    fp = ((pred == 1) & (y == 0)).sum(); tn = ((pred == 0) & (y == 0)).sum()
    print(f"  leak windows caught      {tp}/{tp + fn}   (missed {fn})")
    print(f"  no-leak windows correct  {tn}/{tn + fp}   (false alarms {fp})")
    print("  by condition (window accuracy):")
    for c in ["quiet", "low noise", "high noise", "noise"]:
        for lab, ln in [(1, "leak"), (0, "no-leak")]:
            m = (cond == c) & (y == lab)
            if m.any():
                print(f"    {ln:8s} {c:10s} {100 * (pred[m] == y[m]).mean():5.1f}%  ({m.sum()} windows)")
    print("  per recording (mean leak probability -> decision):")
    for t in np.unique(rec):
        m = rec == t; p = prob[m].mean(); truth = y[m][0]
        ok = "OK " if (p >= 0.5) == truth else "XX "
        print(f"    {ok}{t:4s} truth={'leak' if truth else 'no-leak':7s} p={p:.2f}  [{cond[m][0]}]")


if __name__ == "__main__":
    Xl, Xs, y, rec, cond, used = load()
    print(f"Recordings used: {len(used)}  (leak {sum(u[1]=='leak' for u in used)}, "
          f"no-leak {sum(u[1]!='leak' for u in used)})")
    print("Excluded:", ", ".join(f"{k} ({v})" for k, v in EXCLUDE.items()))
    report("Model A: loudness + shape features", loro(np.hstack([Xl, Xs]), y, rec), y, rec, cond)
    report("Model B: shape only (ignores loudness)", loro(Xs, y, rec), y, rec, cond)
    print("\nPRELIMINARY - single session (S01). Needs more sessions before any claim.")
