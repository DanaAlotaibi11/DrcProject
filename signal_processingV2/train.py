"""
train.py - train and compare leak detectors, then save the best one.

Compares, with leave-one-RECORDING-out cross-validation (each recording is
tested by a model that never saw it):
    A. Logistic regression, 7 frequency bands   (the quick_test.py model)
    B. Logistic regression, 16 frequency bands
    C. Neural network (MLP), 16 frequency bands

Then trains the chosen model on ALL usable recordings and saves it to
model.npz, which predict_leak.py uses.

    python train.py              # compare + save MLP (default)
    python train.py --save logreg

Needs only numpy. Single session (S01) -> results are preliminary.
"""
import argparse
import csv
from pathlib import Path
import numpy as np

HERE = Path(__file__).parent
RAW = HERE / "dataset" / "raw"
MICS = ["mic1", "mic2", "mic3", "mic4"]
WIN_S, SKIP_S = 1.0, 1.0
BANDS7 = [(100, 300), (300, 500), (500, 1000), (1000, 1500), (1500, 2000), (2000, 3000), (3000, 4000)]
_edges = np.geomspace(100, 4000, 17)
BANDS16 = [(float(a), float(b)) for a, b in zip(_edges[:-1], _edges[1:])]

EXCLUDE = {
    "T01": "tap test on the mics",
    "L01": "box filled after ~8 s", "L02": "box filled after ~8 s",
    "L05": "plate filled after ~6 s", "N03": "residual drips",
    "L10": "first ~5 s heavily clipped",
}


# ---------------------------------------------------------------- features
def features(win, fs, bands):
    """win: (n, 4) -> per mic: log band energy (level) + log band share (shape)."""
    out = []
    f = np.fft.rfftfreq(len(win), 1 / fs)
    hann = np.hanning(len(win))
    masks = [(f >= a) & (f < b) for a, b in bands]
    for i in range(win.shape[1]):
        x = win[:, i].astype(float); x -= x.mean()
        s = np.abs(np.fft.rfft(x * hann)) ** 2
        e = np.array([s[m].sum() for m in masks]) + 1e-9
        out += [np.log10(e), np.log10(e / e.sum())]
    return np.concatenate(out)


def condition(r):
    n = r["notes"].lower()
    for k in ("high", "medium", "low"):
        if f"noise {k}" in n:
            return f"{k} noise"
    return "noise" if r["label"] == "noise" else "quiet"


def load(bands, keep_raw=False):
    rows = list(csv.DictReader(open(RAW / "index.csv", encoding="utf-8")))
    X, y, rec, cond, raw, fss = [], [], [], [], [], []
    for r in rows:
        if r["trial"] in EXCLUDE or r["label"] not in ("leak", "normal", "noise"):
            continue
        d = np.load(RAW / r["filename"].replace("\\", "/"))
        fs = float(d["achieved_fs"]); n = int(WIN_S * fs)
        data = np.stack([d[m] for m in MICS], axis=1)
        for s in range(int(SKIP_S * fs), len(data) - n + 1, n):
            X.append(features(data[s:s + n], fs, bands))
            y.append(int(r["label"] == "leak")); rec.append(r["trial"]); cond.append(condition(r))
            if keep_raw:
                raw.append(data[s:s + n]); fss.append(fs)
    if keep_raw:
        return np.array(X), np.array(y), np.array(rec), np.array(cond), raw, np.array(fss)
    return np.array(X), np.array(y), np.array(rec), np.array(cond)


# ---------------------------------------------------------------- models
def _balance(y):
    p = y.mean(); return np.where(y == 1, 0.5 / p, 0.5 / (1 - p))


class LogReg:
    def fit(self, X, y, l2=1.0, iters=3000, lr=0.1):
        sw = _balance(y); self.w = np.zeros(X.shape[1]); self.b = 0.0
        for _ in range(iters):
            g = (self.predict(X) - y) * sw
            self.w -= lr * (X.T @ g / len(y) + l2 * self.w / len(y)); self.b -= lr * g.mean()
        return self

    def predict(self, X):
        return 1 / (1 + np.exp(-(X @ self.w + self.b)))

    def params(self):
        return {"kind": "logreg", "w": self.w, "b": np.array(self.b)}


class MLP:
    """One hidden layer, tanh, Adam, L2, class-balanced. Averaged over seeds."""
    def __init__(self, hidden=16, l2=1e-2, epochs=600, lr=0.01, seeds=5):
        self.h, self.l2, self.ep, self.lr, self.seeds = hidden, l2, epochs, lr, seeds

    def _fit_one(self, X, y, seed):
        rng = np.random.default_rng(seed); d = X.shape[1]
        P = {"W1": rng.normal(0, 1 / np.sqrt(d), (d, self.h)), "b1": np.zeros(self.h),
             "W2": rng.normal(0, 1 / np.sqrt(self.h), self.h), "b2": np.zeros(1)}
        m = {k: np.zeros_like(v) for k, v in P.items()}; v = {k: np.zeros_like(x) for k, x in P.items()}
        sw = _balance(y)
        for t in range(1, self.ep + 1):
            H = np.tanh(X @ P["W1"] + P["b1"]); p = 1 / (1 + np.exp(-(H @ P["W2"] + P["b2"])))
            g = (p - y) * sw / len(y)
            G = {"W2": H.T @ g + self.l2 * P["W2"], "b2": np.array([g.sum()])}
            dH = np.outer(g, P["W2"]) * (1 - H ** 2)
            G["W1"] = X.T @ dH + self.l2 * P["W1"]; G["b1"] = dH.sum(0)
            for k in P:
                m[k] = 0.9 * m[k] + 0.1 * G[k]; v[k] = 0.999 * v[k] + 0.001 * G[k] ** 2
                P[k] -= self.lr * (m[k] / (1 - 0.9 ** t)) / (np.sqrt(v[k] / (1 - 0.999 ** t)) + 1e-8)
        return P

    def fit(self, X, y):
        self.nets = [self._fit_one(X, y, s) for s in range(self.seeds)]; return self

    def predict(self, X):
        ps = [1 / (1 + np.exp(-(np.tanh(X @ P["W1"] + P["b1"]) @ P["W2"] + P["b2"]))) for P in self.nets]
        return np.mean(ps, axis=0)

    def params(self):
        out = {"kind": "mlp", "n": np.array(len(self.nets))}
        for i, P in enumerate(self.nets):
            for k, val in P.items():
                out[f"{k}_{i}"] = val
        return out


# ---------------------------------------------------------------- evaluation
def synth_features(raw, y, cond, fss, idx, n_syn, seed, bands):
    """Synthetic windows from the given (training) indices only."""
    from augment import make_synthetic
    rng = np.random.default_rng(seed)
    n_len = min(len(raw[i]) for i in idx)
    sx, sy = make_synthetic([raw[i] for i in idx], y[idx], cond[idx], n_syn, rng, n_len)
    fs = float(np.median(fss[idx]))
    return np.array([features(w, fs, bands) for w in sx]), np.array(sy)


def loro(make, X, y, rec, aug=None):
    """aug = (raw, cond, fss, n_syn, bands): add synthetic data to each TRAINING fold."""
    prob = np.zeros(len(y))
    for k, t in enumerate(np.unique(rec)):
        te = rec == t; tr = ~te
        Xtr, ytr = X[tr], y[tr]
        if aug:
            raw, cond, fss, n_syn, bands = aug
            sX, sy = synth_features(raw, y, cond, fss, np.where(tr)[0], n_syn, k, bands)
            if len(sy):
                Xtr, ytr = np.vstack([Xtr, sX]), np.concatenate([ytr, sy])
        mu, sd = Xtr.mean(0), Xtr.std(0) + 1e-9
        prob[te] = make().fit((Xtr - mu) / sd, ytr).predict((X[te] - mu) / sd)
    return prob


def summarise(name, prob, y, rec, cond):
    pred = prob >= 0.5
    recs = np.unique(rec)
    rec_ok = sum((prob[rec == t].mean() >= 0.5) == y[rec == t][0] for t in recs)
    fa = (pred & (y == 0)).sum(); miss = (~pred & (y == 1)).sum()
    print(f"\n{name}")
    print(f"  second-level accuracy {100 * (pred == y).mean():5.1f}%   missed leaks {miss}/{(y == 1).sum()}"
          f"   false alarms {fa}/{(y == 0).sum()}   recordings correct {rec_ok}/{len(recs)}")
    for c in ["quiet", "low noise", "medium noise", "high noise", "noise"]:
        line = []
        for lab, ln in [(1, "leak"), (0, "no-leak")]:
            mk = (cond == c) & (y == lab)
            if mk.any():
                line.append(f"{ln} {100 * (pred[mk] == y[mk]).mean():5.1f}% ({mk.sum()})")
        if line:
            print(f"    {c:12s} " + "   ".join(line))
    wrong = [f"{t}(p={prob[rec == t].mean():.2f})" for t in recs
             if (prob[rec == t].mean() >= 0.5) != y[rec == t][0]]
    print("    wrong recordings:", ", ".join(wrong) if wrong else "none")
    return (pred == y).mean()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--save", choices=["mlp", "logreg"], default="mlp")
    ap.add_argument("--synthetic", type=int, default=0,
                    help="synthetic training windows per fold (0 = off). Built from real recordings.")
    ap.add_argument("--skip-compare", action="store_true", help="only train and save")
    a = ap.parse_args()
    X7, y, rec, cond = load(BANDS7)
    X16, _, _, _, raw, fss = load(BANDS16, keep_raw=True)
    aug = (raw, cond, fss, a.synthetic, BANDS16) if a.synthetic > 0 else None
    print(f"{len(np.unique(rec))} recordings, {len(y)} one-second windows "
          f"(leak {y.sum()}, no-leak {(1 - y).sum()}). Excluded: {', '.join(EXCLUDE)}")
    if not a.skip_compare:
        print("Leave-one-recording-out (each recording judged by a model that never saw it):")
        summarise("A. Logistic regression, 7 bands", loro(LogReg, X7, y, rec), y, rec, cond)
        summarise("B. Logistic regression, 16 bands", loro(LogReg, X16, y, rec), y, rec, cond)
        summarise("C. Neural network (MLP), 16 bands", loro(MLP, X16, y, rec), y, rec, cond)
        if aug:
            summarise(f"D. MLP, 16 bands + {a.synthetic} synthetic windows per fold",
                      loro(MLP, X16, y, rec, aug), y, rec, cond)

    Xall, yall = X16, y
    if aug:
        sX, sy = synth_features(raw, y, cond, fss, np.arange(len(y)), a.synthetic, 999, BANDS16)
        Xall, yall = np.vstack([X16, sX]), np.concatenate([y, sy])
    mu, sd = Xall.mean(0), Xall.std(0) + 1e-9
    model = (MLP() if a.save == "mlp" else LogReg()).fit((Xall - mu) / sd, yall)
    np.savez(HERE / "model.npz", mu=mu, sd=sd, bands=np.array(BANDS16), **model.params())
    extra = f" + {a.synthetic} synthetic windows" if aug else ""
    print(f"\nSaved {a.save.upper()} (16 bands) trained on all {len(np.unique(rec))} recordings{extra} -> model.npz")
    print("PRELIMINARY - single session (S01).")
