#!/usr/bin/env python3
"""
to_sc8.py — convert a recorded sc16 IQ capture to sc8, halving disk traffic.

Why
---
Two 56 Msps legs at sc16 are 448 MB/s: 806 GB for 30 minutes, and that much to
read back when replaying. sc8 halves both.

What it costs
-------------
Nothing measurable on this data. The captures sit at ~-32 dBFS RMS, so 8-bit
quantisation noise lands ~18 dB BELOW the recorded thermal noise and raises
the total noise floor by ~0.07 dB. The GNSS signals are ~20 dB below that
thermal noise, which does not matter -- the correlator recovers them from
under the noise either way. What matters is only that quantisation noise stays
well below the recorded noise, and it does. Confirmed on hardware: sc8 on the
wire gave 40-42 satellites at 40 dB-Hz median, same as sc16.

Level is PRESERVED. Like UHD's own sc16->sc8 conversion, this keeps the top 8
bits, so a file replays at the same RF level in either format. Rounding
is round-half-up rather than truncation, which avoids a half-LSB DC offset
that would otherwise appear as a spur at the LO.

The sc16 originals are never modified. Keep them as the masters.

  python3 to_sc8.py /Volumes/GNSS-DATA/drive1/L1_1584.5MHz_56Msps.sc16 \
                    /Volumes/GNSS-DATA/drive1/L2_1223.0MHz_56Msps.sc16

run.json is not touched: it still describes the .sc16 files. To check an .sc8
file, pass it to iq_check.py with --file, --rate, --freq and --fmt sc8.
"""

import argparse
import os
import sys
import time

import numpy as np


def rms_dbfs(x, full_scale):
    """Complex-magnitude RMS in dBFS, from interleaved I/Q integers."""
    if x.size == 0:
        return float("nan")
    v = np.asarray(x, dtype=np.float64)
    return 20 * np.log10(np.sqrt(2.0 * np.mean(v * v)) / full_scale)


def convert(src, dst, chunk_mib=256, verify_mib=64):
    n_in = os.path.getsize(src)
    if n_in % 4:
        print(f"  WARNING: {n_in} bytes is not a multiple of 4 — trailing "
              "partial sample will be dropped")
    samples = n_in // 4
    left = samples * 4               # whole samples only
    part = dst + ".part"             # renamed once finished, so an interrupted
                                     # run cannot pass for a complete file
    per_chunk = (chunk_mib * 1024 * 1024) // 2      # int16 elements
    buf = np.empty(per_chunk, dtype=np.int16)

    clipped = 0
    written = 0
    t0 = time.time()
    with open(src, "rb", buffering=0) as f, open(part, "wb") as o:
        while True:
            got = f.readinto(memoryview(buf).cast("B")[:left])
            if not got:
                break
            left -= got
            n = got // 2                            # whole int16s only
            if n == 0:
                break
            x = buf[:n]
            # Keep the top 8 bits, rounded. int32 intermediate so +128 cannot
            # overflow; numpy's >> is arithmetic, so negatives round correctly.
            y = (x.astype(np.int32) + 128) >> 8
            over = int(np.count_nonzero((y > 127) | (y < -128)))
            if over:
                clipped += over
                np.clip(y, -128, 127, out=y)
            o.write(y.astype(np.int8).tobytes())
            written += n
            if written % (per_chunk * 8) < n:
                pct = 100.0 * written * 2 / n_in
                mbs = written * 2 / 1e6 / max(time.time() - t0, 1e-9)
                print(f"\r  {pct:5.1f}%  {mbs:6.0f} MB/s read", end="", flush=True)
            if got % 2:
                # An odd byte count would desynchronise I/Q for the remainder
                # of the file. Refuse rather than silently corrupt it.
                sys.exit("\n  FATAL: odd byte count from read — aborting so the "
                         "output cannot be silently I/Q-swapped")
    el = time.time() - t0
    print(f"\r  100.0%  {n_in/1e6/max(el,1e-9):6.0f} MB/s read, {el:.0f} s")

    os.replace(part, dst)
    n_out = os.path.getsize(dst)
    ok = (n_out == samples * 2)
    print(f"  in  {n_in/2**30:7.2f} GiB  {samples:,} samples (sc16)")
    print(f"  out {n_out/2**30:7.2f} GiB  {n_out//2:,} samples (sc8)"
          f"   {'OK' if ok else 'SIZE MISMATCH'}")
    if clipped:
        print(f"  clipped {clipped:,} of {samples*2:,} components "
              f"({100.0*clipped/(samples*2):.4f}%)")

    # Level check on matching windows from both files. If these differ by more
    # than a few hundredths of a dB the conversion changed the signal level,
    # which would change the replayed RF level.
    n = (verify_mib * 1024 * 1024) // 2
    for frac in (0.05, 0.5, 0.9):
        off16 = (int(samples * frac) * 4) & ~3
        a = np.fromfile(src, dtype=np.int16, count=n, offset=off16)
        b = np.fromfile(dst, dtype=np.int8, count=n, offset=off16 // 2)
        da, db = rms_dbfs(a, 32768.0), rms_dbfs(b, 128.0)
        d = db - da
        # A small POSITIVE shift is the quantisation noise adding in power to
        # the recorded noise -- expected, and the whole cost of the format.
        # A negative shift, or anything large, means the gain changed, which
        # would change the replayed RF level. Those are different failures and
        # must not share a label.
        if d < -0.02:
            flag = f"GAIN LOST — do not use this file"
        elif d > 0.20:
            flag = f"UNEXPECTED — {d:+.2f} dB is too much for 8-bit rounding"
        else:
            flag = "OK (quantisation noise, level unchanged)"
        print(f"  at {frac*100:4.0f}%: sc16 {da:7.2f} dBFS  ->  sc8 {db:7.2f} dBFS "
              f"  ({d:+.3f} dB)  {flag}")
    return ok


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("files", nargs="+", help="sc16 capture file(s)")
    p.add_argument("--outdir", help="output directory (default: alongside input)")
    p.add_argument("--chunk-mib", type=int, default=256, dest="chunk_mib")
    p.add_argument("--force", action="store_true", help="overwrite existing .sc8")
    a = p.parse_args()

    for src in a.files:
        if not os.path.exists(src):
            sys.exit(f"not found: {src}")
        base = os.path.basename(src)
        stem = base[:-5] if base.endswith(".sc16") else base
        outdir = a.outdir or os.path.dirname(os.path.abspath(src))
        dst = os.path.join(outdir, stem + ".sc8")
        os.makedirs(outdir, exist_ok=True)
        if os.path.exists(dst) and not a.force:
            sys.exit(f"exists (use --force): {dst}")
        need = os.path.getsize(src) // 2
        free = os.statvfs(outdir).f_bavail * os.statvfs(outdir).f_frsize
        if free < need * 1.05:
            sys.exit(f"not enough space in {outdir}: need "
                     f"{need/2**30:.1f} GiB, have {free/2**30:.1f} GiB")
        print(f"\n{base}  ->  {os.path.basename(dst)}")
        if not convert(src, dst, a.chunk_mib):
            sys.exit(f"{dst}: wrong size — do not use it")

    print("\nThe .sc16 originals are unchanged. Keep them as the masters.")


if __name__ == "__main__":
    main()
