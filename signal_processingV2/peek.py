"""
peek.py — is anything actually coming out of the serial port?

Opens the port, reads raw bytes for a few seconds, and reports what arrived.
No framing, no parsing, no assumptions — just bytes. This answers the one
question the logger cannot: whether the problem is upstream of the protocol.

    python peek.py                       # COM3 at 2000000 baud
    python peek.py --port COM5           # different port
    python peek.py --baud 115200         # different baud
    python peek.py --seconds 5

READING THE RESULT
------------------
  bytes = 0
      Nothing is reaching Python. The port name, the cable, or another
      program holding the port. Close the Arduino Serial Monitor completely
      and check Tools -> Port for the real number.

  bytes large, "magic found: False"
      Data is arriving but is not valid blocks. Usually a baud mismatch: the
      board sends at one rate and the driver reads at another, so every byte
      is garbled. Try --baud 921600 and --baud 115200 and see whether the
      byte rate changes in a way that makes sense.

  bytes large, "magic found: True"
      The link is fine and the blocks are there. The problem is downstream,
      in the reader — send me this output.

The expected byte rate for 5 channels at 16 kHz is about 160000 bytes/s, or
roughly 480000 bytes in 3 seconds. A number far below that is a bandwidth
limit; a number near zero is a connection problem.
"""

import argparse
import sys
import time


def main() -> int:
    p = argparse.ArgumentParser(description="Raw serial byte check.")
    p.add_argument("--port", default="COM3")
    p.add_argument("--baud", type=int, default=2_000_000)
    p.add_argument("--seconds", type=float, default=3.0)
    args = p.parse_args()

    try:
        import serial
    except ImportError:
        print("pyserial is not installed.  pip install pyserial")
        return 2

    try:
        ser = serial.Serial(args.port, args.baud, timeout=0.1)
    except Exception as exc:
        print(f"Could not open {args.port} at {args.baud} baud:\n  {exc}")
        print("\nIf this says 'access denied', another program has the port —")
        print("close the Arduino Serial Monitor. If it says the port does not")
        print("exist, check Arduino IDE -> Tools -> Port.")
        return 2

    print(f"Reading {args.port} at {args.baud} baud for {args.seconds:g} s...\n")

    total = 0
    first = b""
    chunks = 0
    buf = bytearray()
    t0 = time.monotonic()

    while time.monotonic() - t0 < args.seconds:
        data = ser.read(8192)
        if data:
            chunks += 1
            total += len(data)
            if not first:
                first = data[:48]
            # Keep a bounded window to search for the block header.
            if len(buf) < 65536:
                buf.extend(data)

    elapsed = time.monotonic() - t0
    ser.close()

    print(f"  bytes received      {total}")
    print(f"  over                {elapsed:.2f} s")
    print(f"  byte rate           {total / elapsed:,.0f} bytes/s")
    print(f"  read calls with data {chunks}")

    if total == 0:
        print("\n  NOTHING ARRIVED.")
        print("  The port opened but no data came through. Check that the")
        print("  Serial Monitor is closed, that Tools -> Port matches, and")
        print("  that the board is actually running the sender sketch.")
        return 1

    print(f"\n  first bytes         {first.hex(' ')}")

    magic_at = buf.find(b"\xAA\x55")
    print(f"  magic 'aa 55' found {magic_at >= 0}", end="")
    if magic_at >= 0:
        print(f"  (first at offset {magic_at})")
    else:
        print()

    if magic_at >= 0:
        import struct
        if len(buf) >= magic_at + 8:
            magic, seq, n_samp, n_ch = struct.unpack_from("<HHHH", buf, magic_at)
            print(f"  header reads        seq={seq} n_samples={n_samp} n_channels={n_ch}")
            if n_ch != 5 or not (1 <= n_samp <= 4096):
                print("  ...which looks wrong — expected n_channels=5 and a")
                print("     sane n_samples, so this may be a coincidental match.")

        # How many block headers in the window? Spacing should be constant.
        offsets = []
        start = magic_at
        while True:
            nxt = buf.find(b"\xAA\x55", start + 1)
            if nxt < 0 or len(offsets) >= 20:
                break
            offsets.append(nxt - start)
            start = nxt
        if offsets:
            print(f"  header spacing      {offsets[:8]}  (should be constant)")

    expected = 16000 * 5 * 2
    ratio = (total / elapsed) / expected
    print(f"\n  expected ~{expected:,} bytes/s for 5 ch at 16 kHz")
    print(f"  achieved {ratio:.1%} of that")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
