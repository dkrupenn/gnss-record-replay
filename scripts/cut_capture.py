#!/usr/bin/env python3
"""
cut_capture.py — cut a time window out of a b200_coherent.py capture.

Both legs are cut at the SAME sample offset, so the fragment stays exactly as
coherent as the original. The new run.json moves every time field (arming
time, first-sample UTC, device time) forward by the cut's start, so the
fragment describes itself correctly.

Meant for sharing: by default the fragment's run.json drops the radio serial
numbers and the correction-stream summary (which names the caster mountpoint
and the GGA position sent to it), and corrections.jsonl is not copied.
Correction data is usually covered by the provider's terms.

  python3 cut_capture.py --load /Volumes/GNSS-DATA/drive1 \\
      --out /Volumes/GNSS-DATA/drive1_cut --start 300 --duration 10 --fmt sc8

--fmt sc8 converts an sc16 capture on the way out, using the same rounding as
to_sc8.py (top 8 bits, round half up), which keeps the signal level.

A recording reveals where it was made: anyone can compute the antenna's
position from the samples. Pick the window with that in mind.
"""

import argparse
import base64
import copy
import json
import os
import sys
from datetime import datetime, timedelta

import numpy as np

BPS = {"sc16": 4, "sc8": 2}
CHUNK = 1 << 22          # samples per read


def shift_iso(ts, seconds):
    if not ts:
        return ts
    return (datetime.fromisoformat(ts) + timedelta(seconds=seconds)).isoformat()


def cut_leg(src, dst, fmt_in, fmt_out, first, n):
    """Copy samples [first, first+n) from src to dst, converting if asked."""
    done = 0
    clipped = 0
    with open(src, "rb") as f, open(dst, "wb") as o:
        f.seek(first * BPS[fmt_in])
        while done < n:
            k = min(CHUNK, n - done)
            raw = f.read(k * BPS[fmt_in])
            if len(raw) != k * BPS[fmt_in]:
                sys.exit(f"{src}: file ends early at sample {first + done:,}")
            if fmt_in == fmt_out:
                o.write(raw)
            else:
                x = np.frombuffer(raw, dtype=np.int16)
                y = (x.astype(np.int32) + 128) >> 8
                clipped += int(np.count_nonzero(y > 127))
                np.clip(y, -128, 127, out=y)
                o.write(y.astype(np.int8).tobytes())
            done += k
    return clipped


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--load", required=True, help="capture directory (with run.json)")
    p.add_argument("--out", required=True, help="new directory for the fragment")
    p.add_argument("--start", type=float, required=True,
                   help="seconds from the first RF sample")
    p.add_argument("--duration", type=float, required=True, help="seconds")
    p.add_argument("--fmt", choices=list(BPS),
                   help="output sample format (default: same as the capture)")
    p.add_argument("--keep-serials", action="store_true", dest="keep_serials",
                   help="keep the radio serial numbers in run.json")
    p.add_argument("--with-corrections", action="store_true", dest="with_corr",
                   help="also cut corrections.jsonl and keep its summary")
    a = p.parse_args()

    with open(os.path.join(a.load, "run.json")) as fh:
        run = json.load(fh)
    fmt_in = run["fmt"]
    fmt_out = a.fmt or fmt_in
    if fmt_in == "sc8" and fmt_out == "sc16":
        sys.exit("sc8 -> sc16 would only add zero bits; keep sc8")
    if a.start < 0 or a.duration <= 0:
        sys.exit("--start must be >= 0 and --duration > 0")
    if os.path.exists(a.out) and os.listdir(a.out):
        sys.exit(f"{a.out} exists and is not empty")
    # Whole microseconds: a whole number of samples at any rate in whole Msps,
    # so both legs are cut at the same instant and the shifted times are exact.
    a.start = round(a.start, 6)

    # Check both legs before writing either, so a refusal leaves nothing behind.
    for leg in run["legs"]:
        have = os.path.getsize(os.path.join(a.load, leg["file"])) // BPS[fmt_in]
        end = round(a.start * leg["rate_sps"]) + round(a.duration * leg["rate_sps"])
        if end > have:
            sys.exit(f"{leg['leg']}: window ends at sample {end:,}, "
                     f"capture has {have:,}")
    os.makedirs(a.out, exist_ok=True)

    new = copy.deepcopy(run)
    new["status"] = "fragment"
    new["fmt"] = fmt_out
    new["duration_s"] = a.duration
    new["fragment"] = {"start_s": a.start, "duration_s": a.duration,
                       "source_fmt": fmt_in}
    for key in ("utc_arm", "utc_rf_start"):
        new[key] = shift_iso(run.get(key), a.start)
    if run.get("t0_device_s") is not None:
        new["t0_device_s"] = run["t0_device_s"] + a.start
    if not a.keep_serials:
        new["serials"] = ["redacted"] * len(run.get("serials", []))

    for leg, nleg in zip(run["legs"], new["legs"]):
        rate = leg["rate_sps"]
        first = round(a.start * rate)
        n = round(a.duration * rate)
        base, _ = os.path.splitext(leg["file"])
        nleg["file"] = f"{base}.{fmt_out}"
        nleg["samples"] = n
        if leg.get("first_ts") is not None:
            nleg["first_ts"] = leg["first_ts"] + first / rate
        gaps = []
        for g in leg.get("gaps", []):
            lo, hi = max(g["at_sample"], first), min(g["at_sample"] + g["n_samples"], first + n)
            if lo < hi:
                gaps.append({"at_sample": lo - first, "n_samples": hi - lo})
        nleg["gaps"] = gaps
        nleg["gap_samples"] = sum(g["n_samples"] for g in gaps)
        # Counted over the whole capture; only the gaps say where loss was.
        nleg["overflows"] = len(gaps)
        nleg.pop("max_off_cpu_ms", None)

        src = os.path.join(a.load, leg["file"])
        dst = os.path.join(a.out, nleg["file"])
        print(f"[cut] {leg['leg']}: samples {first:,} .. {first + n:,} "
              f"({fmt_in} -> {fmt_out}) -> {dst}")
        clipped = cut_leg(src, dst, fmt_in, fmt_out, first, n)
        if clipped:
            print(f"[cut] {leg['leg']}: {clipped:,} components clipped by sc8 rounding")

    corr = run.get("corrections")
    if a.with_corr and corr:
        rf0 = datetime.fromisoformat(run["utc_rf_start"])
        c0 = datetime.fromisoformat(corr["started_utc"])
        lo = (rf0 - c0).total_seconds() + a.start   # window in correction time
        hi = lo + a.duration
        kept = nbytes = 0
        with open(os.path.join(a.load, "corrections.jsonl")) as fi, \
             open(os.path.join(a.out, "corrections.jsonl"), "w") as fo:
            for i, line in enumerate(fi):
                rec = json.loads(line)
                if i == 0 and "_header" in rec:
                    rec["started_utc"] = (c0 + timedelta(seconds=lo)).isoformat()
                    fo.write(json.dumps(rec) + "\n")
                elif lo <= rec["t"] < hi:
                    rec["t"] = round(rec["t"] - lo, 4)
                    fo.write(json.dumps(rec) + "\n")
                    kept += 1
                    nbytes += len(base64.b64decode(rec["d"]))
        new["corrections"] = dict(corr, started_utc=(c0 + timedelta(seconds=lo)).isoformat(),
                                  chunks=kept, bytes=nbytes, path="corrections.jsonl")
        print(f"[cut] corrections: {kept} chunks in the window")
    else:
        new.pop("corrections", None)

    with open(os.path.join(a.out, "run.json"), "w") as fh:
        json.dump(new, fh, indent=2)
        fh.write("\n")
    print(f"[cut] wrote {os.path.join(a.out, 'run.json')}")


if __name__ == "__main__":
    main()
