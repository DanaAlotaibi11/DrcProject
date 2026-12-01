# signal_processing

Acquisition and feature extraction for the ThermaTank acoustic leak-detection
system: four INMP441 microphones on an ESP32, streamed to a laptop, recorded with labels, and reduced to numerical features
for a leak / no-leak classifier.

---

## Files

| File | Runs on | Purpose |
|---|---|---|
| `thermatank_sender.ino` | ESP32 | Samples 4 channels at a fixed rate and streams them as binary blocks. |
| `serial_link.py` | laptop | Shared serial transport: framing, reader threads, drop and corruption accounting, rate measurement. Not run directly. |
| `data_logger.py` | laptop | **Records one labelled trial.** The main collection tool. |
| `arduino_bridge.py` | laptop | Live feature display, for checking the rig. Not for collection. |
| `peek.py` | laptop | Raw byte check — diagnoses a dead or garbled link. |
| `features.py` | laptop | The required feature functions: mean, max peak, RMS, std, FFT, plus a multi-channel wrapper. |
| `extras.py` | laptop | Optional features beyond the brief: windowing, band energy, spectral descriptors. |
| `test_acquisition.py` | laptop | 19 tests for the transport and logger. No hardware needed. |

`extras.py` imports from `features.py`, never the reverse. `data_logger.py` and
`arduino_bridge.py` both import `serial_link.py`.

**Requirements:** `numpy`, `pyserial`. `pytest` for the tests.

```
pip install numpy pyserial
```

---

## Hardware as built

```
bus A   I2S_NUM_0   SCK 33   WS 25   SD 32
          mic1  L/R -> GND
          mic2  L/R -> 3V3
bus B   I2S_NUM_1   SCK 18   WS 19   SD 23
          mic3  L/R -> GND
          mic4  L/R -> 3V3
```

Four acoustic channels. The piezo was removed after the pilot — see
*Findings* below.

Board: DOIT ESP32 DEVKIT V1. Arduino ESP32 core 3.x.

**Channel mapping quirk, verified on this rig:** a microphone with its L/R pin
tied to **GND** appears in the **right** I2S slot, not the left. This is an
ESP32 behaviour, not a wiring fault. The sketch unpacks accordingly. Tap each
mic once after any rewiring and confirm which column moves.

---

## Quick start

### 1. Check the link before every session

```
python data_logger.py --port COM5 --baud 921600 --sample-rate 8000 ^
    --channels mic1,mic2,mic3,mic4 --check-rate --duration 60
```

Saves nothing. Confirms the board is streaming and measures the real sample
rate. Want: achieved rate close to declared, dropped blocks 0, bad checksums 0.

Use `--duration 60`, not 10. Ten-second measurements vary by several percent
run to run; sixty seconds is repeatable to about 0.1%.

### 2. Record a labelled trial

```
python data_logger.py --port COM5 --baud 921600 --sample-rate 8000 ^
    --channels mic1,mic2,mic3,mic4 ^
    --session S01 --trial N01 --label leak --rig valve ^
    --flow-rate-before 18.4 --water-level half --duration 30 ^
    --notes "AC on, building quiet"
```

Baseline, same session, valve shut:

```
python data_logger.py --port COM5 --baud 921600 --sample-rate 8000 ^
    --channels mic1,mic2,mic3,mic4 ^
    --session S01 --trial N02 --label normal --water-level half --duration 30
```

Output per recording:

```
dataset/raw/<label>/<session>_<trial>_<label>.npz     raw samples + rates
dataset/raw/<label>/<session>_<trial>_<label>.json    full metadata
dataset/raw/index.csv                                 one row per recording
```

`index.csv` is the log sheet, written automatically. The logger refuses to
overwrite an existing trial ID.

### 3. Diagnose a broken link

```
python peek.py --port COM5 --baud 921600
```

Reports raw bytes received, whether the block header appears, and what
fraction of the expected rate arrived. Three outcomes, explained in the file.

---

## Analysis

```python
import numpy as np
from signal_processing import features as F, extras as E

d  = np.load("dataset/raw/leak/S01_N01_leak.npz")
fs = float(d["achieved_fs"])        # use the MEASURED rate, not the declared one

F.rms(d["mic1"])
F.frequency_spectrum(d["mic1"], fs)
F.extract_features({c: d[c] for c in ("mic1", "mic2", "mic3", "mic4")}, fs)
E.band_energy(d["mic1"], fs, [(500, 2000)])
E.features_over_time(d["mic1"], fs, window_seconds=0.1)
```

`achieved_fs` is stored in every recording precisely so the analysis never has
to assume the declared rate was the real one.

---

## Design decisions

### Sampling rate is always an argument

Only the frequency-domain functions need it: an FFT returns bin indices, and
`fs` converts bin *k* to a frequency via `f = k · fs / N`. The time-domain
features operate on sample values alone. Keeping `fs` as a parameter means no
hardware decision is baked into the code.

### Calibration enters as one multiplier

Every feature here is linear in amplitude, so the whole counts → volts →
physical-units chain collapses into a single `scale` parameter applied after
the fact. It defaults to 1.0, meaning results are in raw ADC counts.

The microphone half of that constant is `MIC_SHIFT` in the sketch, currently
**14**. The ESP32 sends 16-bit unipolar values: `(raw >> MIC_SHIFT) + 32768`.
Any change to `MIC_SHIFT` must be recorded, or the recordings before and after
are not comparable.

### Invalid input raises `ValueError`

Empty arrays, wrong dimensions, non-numeric data, NaN/Inf, non-positive
sampling rates. Failing loudly catches acquisition bugs where they happen,
rather than letting them surface later as unexplained NaNs.

### Mean, RMS and std overlap on purpose

For a zero-mean AC signal, RMS ≈ standard deviation and the mean ≈ 0. All
three are included because the brief asks for them, and because comparing them
is a cheap diagnostic: `mean` is a **sensor-health / DC-offset check**, not a
leak feature, and `rms ≠ std` means there is a DC offset equal to the
difference.

### Binary transport, not ASCII

The original scripts sent one text line per sample at 115200 baud, which
delivers roughly 440 samples/s with five channels against a 16,000 target.
Binary block framing costs 2 bytes per channel per sample with no text
parsing. Blocks carry a sequence number and a checksum, so lost and corrupted
blocks are counted rather than silently shifting everything after them in
time — and a time shift is a frequency error.

---

## Known constraints

**USB bandwidth is the binding limit.** The board's CP210x USB chip would not
accept 2,000,000 baud — it silently fell back to about 614,400, producing a
stream of garbage that looked like a protocol failure. The practical ceiling
is around 92 kB/s at 921600 baud:

| Configuration | Needs | Fits at 921600? |
|---|---|---|
| 4 ch @ 16 kHz | 128 kB/s | no |
| 4 ch @ 8 kHz | 64 kB/s | yes — current setup, 69% of capacity |
| 5 ch @ 8 kHz | 80 kB/s | yes, but 87% — was noticeably jumpier |

Going above this needs WiFi/TCP or an SD card on the ESP32, not a faster baud
rate.

**The actual sample rate is about 8060 Hz, not 8000.** Consistent across
60-second measurements to within 0.1%. Use `achieved_fs` from the recording.

**The two I2S peripherals start independently.** mic1–mic2 are sample-aligned
with each other and mic3–mic4 with each other, but there is a small constant
offset between the two pairs. Harmless for detection; it matters for
time-difference localisation across pairs. It is constant per power-up, so it
can be calibrated out by recording a sharp clap and cross-correlating a bus-A
channel against a bus-B channel.

**Anti-aliasing** is handled on-chip by the INMP441s, so with the piezo gone
there is no analog filtering left to build. Any future analog sensor added to
an ADC pin would need its own low-pass before the ADC — content above `fs/2`
folds down into the band and nothing in firmware or software can undo it.

---

## Findings so far

From a single loud-leak recording against a matched baseline (session T01):

- **The leak/baseline spectrum ratio peaks at 1.1–1.5 kHz** on all four mics
  and falls off steadily above that, reaching 2.5–6× by 4 kHz from a peak of
  25–55×. The useful band is roughly **500–2000 Hz**.
- **8 kHz sampling is sufficient.** The ratio rolls off well inside the
  Nyquist limit rather than still climbing at the edge, so there is no hidden
  band above 4 kHz. No need to sample faster or to drop microphones.
- **mic1 separates best, mic4 worst** (55× vs 27× at peak), presumably a
  placement effect.
- **The piezo channel was contributing nothing and has been removed.** Its
  ratio sat at ~0.9 flat across the band — marginally *less* energy during the
  leak — and its values swung the full 0–4095 ADC range. It was reading
  interference, not vibration, because it had no op-amp front end: a piezo is
  a high-impedance source and needs a buffer, gain, and an anti-aliasing
  low-pass before an ADC.

  Stated precisely for the report: **the piezo channel had no front-end
  amplifier and so contributed nothing.** That is a scope decision. It is not
  evidence that vibration sensing does not work for this problem, and the data
  does not support that stronger claim.

Caveat: one loud leak against one baseline. The band may shift for much
smaller flow rates; recheck at the lowest rate once pilot data exists.

---

## What still needs real data

The brief asks which functions require validation with real sensor readings.

### Already verified — pure maths

`signal_mean`, `max_peak`, `rms`, `std_dev`, `frequency_spectrum` and the
framing logic are deterministic and tested against synthetic signals with
known answers (a 1 kHz sine of amplitude 2.0 must give RMS 1.414, peak 2.0,
and one spectral peak at 1 kHz). These will not change when more data arrives.

### Requires real data

| Item | Status |
|---|---|
| Sampling rate | measured: ~8060 Hz (re-measure after dropping to 4 channels) |
| Useful frequency band | measured: ~500–2000 Hz, one leak only |
| `scale` calibration constants | not yet determined; needs sensor datasheets |
| Window length / overlap | not yet chosen |
| Which features separate leak from no-leak | not yet tested |
| Detection thresholds | deliberately **not defined** — no threshold appears anywhere in this code |

### Collection plan

Full factorial: 3 water levels × 3 flow rates × 5 repeats = 45 leak
recordings, with matched baselines interleaved (valve shut, same session, same
water level). One session per day, each session a complete replicate, so
neither water level nor flow rate correlates with session conditions.

Split train/test by **whole session**, never randomly — adjacent windows from
one recording are near-identical, so a random split inflates the score. Cross-
validate across the training sessions with the folds aligned to sessions, and
reserve one entire session, chosen in advance, as the test set.

Augmentation (added room noise, gain changes, time shifts) applies to the
**training data only**, and always after the split, never before.

---

## Testing

```
python -m pytest test_acquisition.py -v
```

19 tests covering block framing, dropped-block detection, checksum rejection,
resynchronisation after corruption, the ASCII fallback, and the logger's
metadata, index and overwrite-refusal behaviour. A fake serial object replays
bytes, so none of it needs hardware.
