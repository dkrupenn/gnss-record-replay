#!/usr/bin/env python3
"""
compare_runs.py — did these runs fix on the same position?

FIXED duty says how long the receiver claimed a fix. It cannot say whether the
fix was right: a wrong set of integer ambiguities reads FIXED exactly like the
right one, until the receiver's own validation rejects it. But every run
replays the same signal, so every correct fix must give the same position.
This reads the per-epoch CSVs run_cmfix.sh writes, splits each run into its
contiguous FIXED segments, and measures how far each segment is from the
others.

  ./compare_runs.py /tmp/test7-*.csv
  ./compare_runs.py /tmp/test7-3.csv        one run: do its own segments agree?

A segment that is decimetres off while the receiver reported centimetre
accuracy is a wrong fix the receiver was confident about.

STATIC CAPTURE  Every segment is compared with one point, the per-axis median
                of every FIXED epoch. It is weighted by how long each solution
                was held, so a minority of bad segments cannot move it.
MOVING CAPTURE  Detected from the positions. Each epoch is compared with the
                median of all solutions for the same GPS time, so it needs
                several runs. One run of a moving capture cannot be checked.

Either way the reference needs a majority of right answers: three runs is the
minimum that can outvote one wrong one.

The tolerances are 5 cm horizontal and 10 cm vertical. On a static capture, 16
FIXED segments from 18 runs, correct fixes agreed to 0.4-3.5 cm horizontally
and 0.5-5.0 cm vertically; the one wrong fix was 100 cm and 247 cm off while
reporting 3 cm accuracy. Fixes reached within the first 90 s were the least
accurate, up to 11 cm vertically. The tolerances have not been measured on a
moving capture.

NAV-PVT gives latitude and longitude to 1e-7 degrees, about 1.1 cm, so
horizontal scatter under that is rounding, not the receiver.

Exit status: 0 when the segments agree, 1 when one disagrees, 2 on a usage
error, 3 when there was nothing to compare.
"""
import argparse
import csv
import math
import os
import statistics
import sys

# WGS84. The receiver reports ellipsoidal coordinates on this datum.
A = 6378137.0
E2 = 6.69437999014e-3

H_TOL_CM = 5.0
V_TOL_CM = 10.0
# A single FIXED epoch between two FLOATs is a flicker, not a solution; two is
# the shortest run worth giving a position. An observed wrong re-fix lasted
# three epochs, so this must not be set higher than that.
MIN_SEG = 2
# A static antenna scatters by centimetres inside one FIXED segment, and even a
# wrong fix is only metres off.
MOVING_IN_SEGMENT_M = 1.0
MOVING_OVERALL_M = 20.0


def _num(v, cast=float):
    if v is None or v == "":
        return None
    try:
        return cast(v)
    except ValueError:
        return None


def from_csv(r):
    """One CSV row, given as a dict of column name to text or number."""
    return {"t": _num(r.get("t_s")),
            "carr": _num(r.get("carrSoln"), int),
            "lat": _num(r.get("lat_deg")),
            "lon": _num(r.get("lon_deg")),
            "h": _num(r.get("height_m")),
            "hacc": _num(r.get("hAcc_m")),
            "vacc": _num(r.get("vAcc_m")),
            "itow": _num(r.get("itow_ms"))}


def load(path):
    """Rows from one run's CSV, and whether it carries position at all."""
    with open(path, newline="") as fh:
        rd = csv.DictReader(fh)
        rows = [from_csv(r) for r in rd]
        has_pos = "lat_deg" in (rd.fieldnames or [])
    return [r for r in rows if r["t"] is not None], has_pos


def enu(lat, lon, h, ref):
    """Offset of (lat, lon, h) from ref as local north, east, up in metres.

    A tangent-plane approximation, exact to far better than the NAV-PVT
    resolution over the centimetres-to-metres spans this compares.
    """
    lat0, lon0, h0 = ref
    phi = math.radians(lat0)
    w = math.sqrt(1.0 - E2 * math.sin(phi) ** 2)
    meridional = A * (1.0 - E2) / w ** 3
    prime_vertical = A / w
    return (math.radians(lat - lat0) * meridional,
            math.radians(lon - lon0) * prime_vertical * math.cos(phi),
            h - h0)


def offset(row, ref):
    return enu(row["lat"], row["lon"], row["h"], ref)


def status(rows):
    """(time to FIXED, FIXED-after fraction, epochs after fix, FIXED drops).

    FIXED-after is computed the way replay_corrections.py prints it, over
    every epoch from the first fix onward, so the two agree.
    """
    first = next((r["t"] for r in rows if r["carr"] == 2), None)
    drops = sum(1 for a, b in zip(rows, rows[1:])
                if a["carr"] == 2 and b["carr"] != 2)
    if first is None:
        return None, None, 0, drops
    after = [r for r in rows if r["t"] >= first]
    return (first, sum(1 for r in after if r["carr"] == 2) / len(after),
            len(after), drops)


def segments(rows, min_epochs=MIN_SEG):
    """Contiguous runs of FIXED epochs that carry a position."""
    out, cur = [], []
    for r in rows:
        if r["carr"] == 2 and None not in (r["lat"], r["lon"], r["h"]):
            cur.append(r)
            continue
        if len(cur) >= min_epochs:
            out.append(cur)
        cur = []
    if len(cur) >= min_epochs:
        out.append(cur)
    return out


def consensus(fixed_rows):
    """Per-axis median of every FIXED epoch: weighted by hold time."""
    return (statistics.median([r["lat"] for r in fixed_rows]),
            statistics.median([r["lon"] for r in fixed_rows]),
            statistics.median([r["h"] for r in fixed_rows]))


def is_moving(segs):
    """Whether the recorded antenna moved."""
    for seg in segs:
        mid = consensus(seg)
        if any(math.hypot(*offset(r, mid)[:2]) > MOVING_IN_SEGMENT_M
               for r in seg):
            return True
    ref = consensus([r for s in segs for r in s])
    return any(math.hypot(*offset(r, ref)[:2]) > MOVING_OVERALL_M
               for s in segs for r in s)


def moving_offsets(segs):
    """Per segment, its offsets from the median of all solutions for the same
    GPS time. Epochs only one segment covers are left out: comparing a
    solution with itself would always agree."""
    at = {}
    for seg in segs:
        for r in seg:
            if r["itow"] is not None:
                at.setdefault(round(r["itow"]), []).append(r)
    refs = {k: consensus(v) for k, v in at.items() if len(v) >= 2}
    return [[offset(r, refs[round(r["itow"])]) for r in seg
             if r["itow"] is not None and round(r["itow"]) in refs]
            for seg in segs]


def segment_stats(seg, offs):
    """Mean offset, scatter around it and claimed accuracy, in cm."""
    dn = statistics.fmean(o[0] for o in offs)
    de = statistics.fmean(o[1] for o in offs)
    du = statistics.fmean(o[2] for o in offs)
    spread = sorted(math.hypot(o[0] - dn, o[1] - de) for o in offs)
    p95 = spread[min(len(spread) - 1, int(0.95 * len(spread)))]
    hacc = [r["hacc"] for r in seg if r["hacc"] is not None]
    vacc = [r["vacc"] for r in seg if r["vacc"] is not None]
    return {"t0": seg[0]["t"], "t1": seg[-1]["t"], "n": len(offs),
            "dn": dn * 100, "de": de * 100, "du": du * 100,
            "horiz": math.hypot(dn, de) * 100, "scatter": p95 * 100,
            "hacc": statistics.median(hacc) * 100 if hacc else None,
            "vacc": statistics.median(vacc) * 100 if vacc else None}


def position_report(runs, h_tol=H_TOL_CM, v_tol=V_TOL_CM,
                    min_epochs=MIN_SEG, out=print):
    """Print every FIXED segment against the reference.

    runs is a list of (name, rows). Returns the number of disagreeing
    segments, or None when nothing could be compared.
    """
    named = [(name, s) for name, rows in runs
             for s in segments(rows, min_epochs)]
    if not named:
        return None
    segs = [s for _, s in named]
    n_runs = len({name for name, _ in named})
    if is_moving(segs):
        offs = moving_offsets(segs)
        if not any(offs):
            out("moving capture: no two solutions cover the same GPS time, so "
                "the fixes cannot be")
            out("checked. Compare several runs of the capture.")
            return None
        out(f"moving capture: each FIXED epoch against the median of all "
            f"solutions for that GPS time, {n_runs} run(s)")
    else:
        pooled = [r for s in segs for r in s]
        ref = consensus(pooled)
        offs = [[offset(r, ref) for r in s] for s in segs]
        out(f"FIXED segments against the median of {len(pooled)} FIXED epochs "
            f"from {n_runs} run(s)")
    out(f"tolerance {h_tol:g} cm horizontal, {v_tol:g} cm vertical")
    width = max(8, max(len(name) for name, _ in named))
    out(f"  {'run':<{width}} seg  t (s)          ep   dN cm   dE cm   dU cm"
        f"  horiz  scatter  hAcc  vAcc")
    bad = 0
    seg_no = {}
    for (name, s), o in zip(named, offs):
        seg_no[name] = seg_no.get(name, 0) + 1
        head = f"  {name:<{width}} {seg_no[name]:>3}  "
        if not o:
            out(f"{head}{s[0]['t']:6.1f}-{s[-1]['t']:<6.1f}    -  "
                f"nothing to compare it with")
            continue
        st = segment_stats(s, o)
        off = st["horiz"] > h_tol or abs(st["du"]) > v_tol
        bad += off
        acc = (f"{st['hacc']:5.1f} {st['vacc']:5.1f}"
               if st["hacc"] is not None and st["vacc"] is not None
               else "    -     -")
        out(f"{head}{st['t0']:6.1f}-{st['t1']:<6.1f} {st['n']:>4}  "
            f"{st['dn']:+6.1f}  {st['de']:+6.1f}  {st['du']:+6.1f}"
            f"  {st['horiz']:5.1f}  {st['scatter']:6.1f}  {acc}"
            + ("   DISAGREES" if off else ""))
    if len(segs) == 1:
        out("  one segment: nothing to compare it with — compare several runs")
        return None
    elif bad and len(segs) == 2:
        out("  with only two segments the reference lies between them, so this "
            "cannot say which is wrong")
    return bad


def main(argv=None):
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("csv", nargs="+",
                   help="per-epoch CSVs written by run_cmfix.sh, all from one "
                        "capture")
    p.add_argument("--h-tol", type=float, default=H_TOL_CM, dest="h_tol",
                   help=f"horizontal tolerance, cm (default {H_TOL_CM:g})")
    p.add_argument("--v-tol", type=float, default=V_TOL_CM, dest="v_tol",
                   help=f"vertical tolerance, cm (default {V_TOL_CM:g})")
    p.add_argument("--min-epochs", type=int, default=MIN_SEG, dest="min_epochs",
                   help=f"shortest FIXED segment given a position "
                        f"(default {MIN_SEG})")
    a = p.parse_args(argv)

    runs, no_pos = [], []
    for path in a.csv:
        try:
            rows, has_pos = load(path)
        except (OSError, csv.Error, UnicodeDecodeError) as exc:
            print(f"cannot read {path}: {exc}", file=sys.stderr)
            return 2
        name = os.path.basename(path)
        name = name[:-4] if name.endswith(".csv") else name
        runs.append((name, rows))
        if not has_pos:
            no_pos.append(name)

    width = max(8, max(len(n) for n, _ in runs))
    print(f"{'run':<{width}}  time to FIXED  FIXED after  drops  epochs")
    for name, rows in runs:
        first, after, _, drops = status(rows)
        ttf = f"{first:9.1f} s" if first is not None else "      never"
        pct = f"{after * 100:9.1f}%" if after is not None else "         -"
        print(f"{name:<{width}}  {ttf}    {pct}  {drops:5d}  {len(rows):6d}")
    print()
    if no_pos:
        print(f"no position columns in: {', '.join(no_pos)}\n")

    bad = position_report([r for r in runs if r[0] not in no_pos],
                          a.h_tol, a.v_tol, a.min_epochs)
    print()
    if bad is None:
        print("verdict: nothing to compare, so whether the fixes were right "
              "is unknown.")
        return 3
    if bad:
        print(f"verdict: {bad} FIXED segment(s) disagree. A segment far off "
              f"while reporting centimetre")
        print("         accuracy is a wrong fix the receiver was confident in.")
        return 1
    print("verdict: every FIXED segment that could be compared agrees within "
          "tolerance.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
