"""
test_acquisition.py — tests the transport and the logger without hardware.

A fake serial object replays bytes, so framing, drop detection, checksum
rejection, resynchronisation and the recording/metadata path can all be
verified before the circuit exists.

Run with:  python -m pytest test_acquisition.py -v
"""

import csv
import json
import struct
import sys
import threading
import time
import types
from pathlib import Path
from queue import Queue

import numpy as np
import pytest

from serial_link import (
    HEADER_FMT,
    MAGIC,
    LinkStats,
    ascii_reader,
    binary_reader,
    build_block,
    verify_checksum,
)

N_CH = 5


class FakeSerial:
    """Replays a fixed byte string, then returns empty reads.

    `rate` paces delivery in bytes/second, so a recording of N seconds really
    takes N seconds and the measured sample rate means something. Without
    pacing the whole stream arrives instantly and every rate check is
    meaningless. rate=None replays as fast as possible, which is what the
    pure framing tests want.
    """

    def __init__(self, data: bytes, chunk: int = 512, rate: float | None = None):
        self.data = data
        self.pos = 0
        self.chunk = chunk
        self.rate = rate
        self.t0 = time.monotonic()

    def _available(self) -> int:
        if self.rate is None:
            return len(self.data)
        return int((time.monotonic() - self.t0) * self.rate)

    def read(self, n: int = 1) -> bytes:
        limit = min(self._available(), len(self.data))
        if self.pos >= limit:
            time.sleep(0.001)
            return b""
        end = min(self.pos + min(n, self.chunk), limit)
        out = self.data[self.pos:end]
        self.pos = end
        return out

    def readline(self) -> bytes:
        if self.pos >= len(self.data):
            time.sleep(0.001)
            return b""
        nl = self.data.find(b"\n", self.pos)
        end = len(self.data) if nl < 0 else nl + 1
        out = self.data[self.pos:end]
        self.pos = end
        return out

    def close(self):
        pass


def samples(n: int, seed: int = 0, channels: int = N_CH) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(0, 4096, size=(n, channels), dtype=np.uint16)


def run_reader(data: bytes, reader=binary_reader, settle: float = 0.3,
               channels: int = N_CH, chunk: int = 512):
    ser = FakeSerial(data, chunk=chunk)
    q: Queue = Queue()
    stats = LinkStats()
    stop = threading.Event()
    t = threading.Thread(target=reader, args=(ser, q, stats, stop, channels), daemon=True)
    t.start()
    time.sleep(settle)
    stop.set()
    t.join(timeout=1.0)
    blocks = []
    while not q.empty():
        blocks.append(q.get())
    return blocks, stats


# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------

def test_roundtrip_preserves_all_five_channels():
    s = samples(128)
    blocks, stats = run_reader(build_block(0, s))
    assert len(blocks) == 1
    np.testing.assert_array_equal(blocks[0], s)
    assert stats.snapshot()["samples"] == 128


def test_header_layout_matches_the_documented_format():
    s = samples(8)
    blob = build_block(7, s)
    magic, seq, n, n_ch = struct.unpack_from(HEADER_FMT, blob, 0)
    assert (magic, seq, n, n_ch) == (MAGIC, 7, 8, N_CH)
    assert len(blob) == 8 + 8 * N_CH * 2 + 2


def test_checksum_catches_a_flipped_bit():
    s = samples(16)
    good = int(s.sum(dtype=np.uint64) % 65536)
    assert verify_checksum(s.tobytes(), good)
    assert not verify_checksum(s.tobytes(), (good + 1) % 65536)


def test_many_blocks_decode_in_order():
    sets = [samples(64, seed=i) for i in range(10)]
    blob = b"".join(build_block(i, s) for i, s in enumerate(sets))
    blocks, stats = run_reader(blob)
    assert len(blocks) == 10
    for got, want in zip(blocks, sets):
        np.testing.assert_array_equal(got, want)
    assert stats.snapshot()["dropped_blocks"] == 0


def test_block_split_across_small_reads_is_reassembled():
    s = samples(200)
    blocks, _ = run_reader(build_block(0, s), chunk=7, settle=0.8)
    assert len(blocks) == 1
    np.testing.assert_array_equal(blocks[0], s)


def test_three_channel_rig_also_works():
    s = samples(32, channels=3)
    blocks, _ = run_reader(build_block(0, s), channels=3)
    assert len(blocks) == 1
    np.testing.assert_array_equal(blocks[0], s)


# ---------------------------------------------------------------------------
# Error detection — absent from the original scripts
# ---------------------------------------------------------------------------

def test_missing_block_is_counted_in_samples_not_hidden():
    a = build_block(0, samples(64, seed=1))
    c = build_block(2, samples(64, seed=3))        # seq 1 never arrives
    blocks, stats = run_reader(a + c)
    snap = stats.snapshot()
    assert len(blocks) == 2
    assert snap["dropped_blocks"] == 1
    assert snap["dropped_samples"] == 64


def test_sequence_wraparound_is_not_a_false_drop():
    a = build_block(65535, samples(8, seed=1))
    b = build_block(0, samples(8, seed=2))
    _, stats = run_reader(a + b)
    assert stats.snapshot()["dropped_blocks"] == 0


def test_corrupted_payload_is_rejected():
    blob = bytearray(build_block(0, samples(16)))
    blob[14] ^= 0xFF
    blocks, stats = run_reader(bytes(blob))
    assert blocks == []
    assert stats.snapshot()["bad_checksum"] >= 1


def test_reader_resyncs_after_garbage():
    good = samples(16, seed=5)
    blocks, stats = run_reader(b"\x00\x01garbage\xff" + build_block(0, good))
    assert len(blocks) == 1
    np.testing.assert_array_equal(blocks[0], good)
    assert stats.snapshot()["resyncs"] >= 1


def test_absurd_length_field_does_not_hang_the_reader():
    bogus = struct.pack(HEADER_FMT, MAGIC, 0, 60000, N_CH)
    blocks, _ = run_reader(bogus + build_block(1, samples(8, seed=9)))
    assert len(blocks) == 1


def test_wrong_channel_count_in_header_is_rejected():
    # Firmware sending 3 channels while we expect 5 must not be misparsed.
    blob = build_block(0, samples(16, channels=3))
    blocks, stats = run_reader(blob, channels=5)
    assert blocks == []
    assert stats.snapshot()["resyncs"] >= 1


def test_build_block_rejects_bad_shapes():
    with pytest.raises(ValueError):
        build_block(0, np.zeros(10, dtype=np.uint16))          # 1-D
    with pytest.raises(ValueError):
        build_block(0, np.zeros((0, 5), dtype=np.uint16))      # empty


# ---------------------------------------------------------------------------
# ASCII fallback
# ---------------------------------------------------------------------------

def test_ascii_reader_counts_malformed_lines_instead_of_hiding_them():
    lines = b"1,2,3,4,5\n" * 300 + b"1,2,oops,4,5\n" + b"7,8\n" + b"1,2,3,4,5\n" * 300
    blocks, stats = run_reader(lines, reader=ascii_reader, settle=0.6)
    snap = stats.snapshot()
    assert snap["bad_lines"] == 2
    assert snap["samples"] == 600
    assert sum(b.shape[0] for b in blocks) == 600


# ---------------------------------------------------------------------------
# Logger: metadata, index, refusal to overwrite
# ---------------------------------------------------------------------------

def paced_stream(seconds: float = 3.0, fs: int = 16000, block: int = 256,
                 channels: int = N_CH) -> tuple[bytes, float]:
    """Build enough blocks for `seconds` of streaming, plus the byte rate
    that corresponds to the declared sample rate."""
    n_blocks = int(seconds * fs / block) + 4
    data = b"".join(
        build_block(i, samples(block, seed=i % 97, channels=channels))
        for i in range(n_blocks)
    )
    bytes_per_block = len(data) / n_blocks
    byte_rate = bytes_per_block * (fs / block)
    return data, byte_rate


def _install_fake_serial(stream: bytes, rate: float | None = None):
    """Patch pyserial so data_logger opens a FakeSerial."""
    mod = types.ModuleType("serial")

    class _S(FakeSerial):
        def __init__(self, *a, **k):
            super().__init__(stream, chunk=8192, rate=rate)

    mod.Serial = _S
    mod.SerialException = Exception
    sys.modules["serial"] = mod


def test_logger_writes_npz_json_and_index(tmp_path, monkeypatch):
    import data_logger

    stream, byte_rate = paced_stream(seconds=3.0)
    _install_fake_serial(stream, rate=byte_rate)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)

    rc = data_logger.main([
        "--port", "FAKE", "--session", "S01", "--trial", "N01",
        "--label", "leak", "--rig", "valve",
        "--flow-rate-before", "18.4", "--flow-rate-after", "17.9",
        "--water-level", "half", "--duration", "1",
        "--output-dir", str(tmp_path), "--notes", "unit test",
    ])
    assert rc == 0

    npz = tmp_path / "leak" / "S01_N01_leak.npz"
    meta = tmp_path / "leak" / "S01_N01_leak.json"
    index = tmp_path / "index.csv"
    assert npz.exists() and meta.exists() and index.exists()

    d = np.load(npz)
    for name in ("mic1", "mic2", "mic3", "mic4", "vibration"):
        assert name in d.files
    assert float(d["fs"]) == 16000.0

    m = json.loads(meta.read_text())
    assert m["flow_rate_before_ml_min"] == 18.4
    assert m["flow_rate_after_ml_min"] == 17.9
    assert m["water_level"] == "half"
    assert m["session"] == "S01"
    assert m["complete"] is True
    assert "achieved_fs_hz" in m and "rate_ratio" in m

    rows = list(csv.DictReader(index.open()))
    assert len(rows) == 1
    assert rows[0]["label"] == "leak"
    assert rows[0]["water_level"] == "half"
    assert rows[0]["flow_rate_before_ml_min"] == "18.4"


def test_logger_refuses_to_overwrite_an_existing_trial(tmp_path, monkeypatch):
    import data_logger

    folder = tmp_path / "normal"
    folder.mkdir(parents=True)
    (folder / "S01_N02_normal.npz").write_bytes(b"existing")

    stream, byte_rate = paced_stream(seconds=3.0)
    _install_fake_serial(stream, rate=byte_rate)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)

    with pytest.raises(FileExistsError):
        data_logger.main([
            "--port", "FAKE", "--session", "S01", "--trial", "N02",
            "--label", "normal", "--duration", "1",
            "--output-dir", str(tmp_path),
        ])


def test_leak_recording_requires_a_flow_rate(tmp_path):
    import data_logger
    with pytest.raises(SystemExit):
        data_logger.main([
            "--port", "FAKE", "--session", "S01", "--trial", "N03",
            "--label", "leak", "--duration", "1",
            "--output-dir", str(tmp_path),
        ])


def test_real_recording_requires_session_trial_and_label(tmp_path):
    import data_logger
    with pytest.raises(SystemExit):
        data_logger.main([
            "--port", "FAKE", "--duration", "1",
            "--output-dir", str(tmp_path),
        ])


def test_index_accumulates_rows_across_recordings(tmp_path, monkeypatch):
    import data_logger
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)

    for trial, label in (("N01", "leak"), ("N02", "normal")):
        stream, byte_rate = paced_stream(seconds=3.0)
        _install_fake_serial(stream, rate=byte_rate)
        argv = ["--port", "FAKE", "--session", "S02", "--trial", trial,
                "--label", label, "--duration", "1",
                "--output-dir", str(tmp_path)]
        if label == "leak":
            argv += ["--flow-rate-before", "9.1", "--flow-rate-after", "8.7"]
        assert data_logger.main(argv) == 0

    rows = list(csv.DictReader((tmp_path / "index.csv").open()))
    assert [r["trial"] for r in rows] == ["N01", "N02"]
    assert [r["label"] for r in rows] == ["leak", "normal"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
