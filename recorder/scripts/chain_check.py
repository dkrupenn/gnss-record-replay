#!/usr/bin/env python3
"""
chain_check.py — can this machine actually sustain a capture?

An installed toolchain proves nothing about throughput. This moves samples.
Run it before trusting a long capture on new hardware, and run it first when a bench that used to record clean starts dropping data.

Three layers, each isolating one link, cheapest first:

  1 disk   sustained write to the capture volume, no radio involved
  2 usb    radio to host with no disk (UHD's benchmark_rate), each unit alone
           and then both at once
  3 full   the real recorder, both legs to disk, at production settings

The layering IS the diagnosis. No single number tells you which link is short;
the combination does:

  layer 1 fails                  the volume cannot keep up on its own
  2 alone passes, 2 both fails   the two radios are sharing USB bandwidth
  1 and 2 pass, 3 fails          disk and USB only contend when combined
  all pass                       the chain carries a capture

Required rate is rate x 4 bytes x 2 legs: sc16 is 4 bytes per sample, and both
legs run at once. At 56 Msps that is 448 MB/s sustained, which is most of what
one USB 3 controller can deliver -- which is exactly why layer 2 tests both
units simultaneously and not just one at a time.

Two measurement details that decide whether the numbers mean anything:

  The disk write bypasses the page cache (F_NOCACHE). Without that, a 32 GB
  write on a machine with 64 GB of RAM partly measures RAM, and reports a
  number the drive cannot hold for a 1 TB capture.

  Drops are NOT visible in file size. The recorder zero-fills overflowed
  samples on purpose, to keep the time base intact, so every capture file is
  exactly the length you asked for whether or not data was lost. Layer 3 reads
  gap_samples out of run.json instead.

  ./chain_check.py --volume /Volumes/GNSS-DATA
  ./chain_check.py --volume /Volumes/GNSS-DATA --layers 1
  ./chain_check.py --volume /Volumes/GNSS-DATA --disk-gb 100   # before a long run
"""
import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

# macOS: tell the kernel not to cache this file's pages, so a sustained-write
# measurement measures the drive. There is no O_DIRECT here.
F_NOCACHE = 48

SC16_BYTES = 4          # complex int16: 2 for I, 2 for Q
LEGS = 2
CHUNK = 8 << 20         # 8 MiB writes: large enough not to be syscall-bound
SAMPLE_S = 0.25         # rate samples: fine enough that a fast drive
MIN_TREND_S = 3.0       # still yields a trend before the test ends

UHD_PYTHON = os.environ.get("UHD_PYTHON", "/opt/local/bin/python3.10")
BENCHMARK = "/opt/local/share/uhd/examples/benchmark_rate"
UHD_FIND = "/opt/local/bin/uhd_find_devices"

HERE = os.path.dirname(os.path.abspath(__file__))

# One overrun at stream start is benchmark_rate issuing the stream command and
# the first recv() arriving late. It is a property of the harness, not of the
# chain, and refusing a chain over a single lost sample in 1.68 billion trains
# people to ignore the check. Judge sustained loss instead: 1e-6 of a 56 Msps
# stream is 56 samples a second, which a capture would notice.
MAX_LOSS_FRAC = 1e-6
STARTUP_OVERRUNS = 1
OPEN_S = 8                   # time for the next radio to open and stream
MIN_RECEIVED_FRAC = 0.95     # allows for stream start-up inside the timed window


def recorder_nframes(default=1024):
    """Read NFRAMES out of b200_coherent.py instead of carrying a copy.

    This script hardcoded 64 under a comment saying layer 2 "must ask for the
    same thing the recorder asks for or it is not a rehearsal" -- while the
    recorder had moved to 1024. 64 is the depth its own comment records as
    "rare residual overflow (4 in 900 s)", against "1024 ... verified
    56.00 Msps, 0 overflows". So layer 2 was faithfully reproducing a buffer
    depth nothing uses, and reporting its documented behaviour as a fault:
    1 dropped, 1 overrun, every run, while layer 3 on the same hardware got
    zero. Importing the module is not an option -- it needs uhd, which only
    the MacPorts interpreter has.
    """
    try:
        with open(os.path.join(HERE, "b200_coherent.py"), encoding="utf-8") as fh:
            m = re.search(r"^NFRAMES\s*=\s*(\d+)", fh.read(), re.M)
        if m:
            return int(m.group(1))
    except OSError:
        pass
    return default


def stream_args():
    return f"recv_frame_size=16360,num_recv_frames={recorder_nframes()}"


def mb(bytes_per_s):
    return f"{bytes_per_s / 1e6:,.0f} MB/s"


class Report:
    """Collects verdicts so the diagnosis at the end can read the combination
    rather than just the last failure."""

    def __init__(self):
        self.rows = []
        self.no_result = False      # a radio test never got as far as a rate

    def add(self, layer, name, ok, detail):
        self.rows.append({"layer": layer, "name": name,
                          "ok": bool(ok), "detail": detail})
        mark = "\033[32mok\033[0m  " if ok else "\033[31mFAIL\033[0m"
        print(f"  {mark}  {name}: {detail}")
        return ok

    def ok(self, layer=None, name=None):
        rows = [r for r in self.rows
                if (layer is None or r["layer"] == layer)
                and (name is None or r["name"] == name)]
        return bool(rows) and all(r["ok"] for r in rows)

    def ran(self, layer):
        return any(r["layer"] == layer for r in self.rows)


# ── layer 1: disk ────────────────────────────────────────────────────────────
def disk_write(path, total_bytes, required):
    """Sustained write, timed per chunk so the trend is visible.

    The average alone hides the failure that matters: consumer NVMe absorbs the
    first tens of GB into an SLC cache at full speed and then falls off a cliff
    to its native TLC/QLC rate. A capture is 250-750 GB, so it lives entirely
    past that cliff. Comparing the opening third with the closing third catches
    it in a much shorter test than writing until it shows up in the average.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    buf = os.urandom(CHUNK)   # not zeros: a compressing controller would lie
    marks = []
    cached = False
    try:
        try:
            fcntl.fcntl(fd, F_NOCACHE, 1)
        except OSError:
            # Worth saying out loud rather than swallowing: without this the
            # number is partly RAM, and a drive that looks fast here will
            # still stall a capture.
            cached = True
        written = 0
        t0 = time.monotonic()
        last = t0
        while written < total_bytes:
            n = os.write(fd, buf)
            written += n
            now = time.monotonic()
            if now - last >= SAMPLE_S:
                marks.append((written, now - t0))
                # Only on a terminal: \r does not overwrite anything in a
                # captured log, it just runs the samples together.
                if sys.stdout.isatty():
                    pct = 100.0 * written / total_bytes
                    print(f"\r        {pct:5.1f}%  "
                          f"{mb(written / (now - t0))} average   ",
                          end="", flush=True)
                last = now
        os.fsync(fd)
        elapsed = time.monotonic() - t0
    finally:
        os.close(fd)
    if sys.stdout.isatty():
        print("\r" + " " * 48 + "\r", end="")

    overall = written / elapsed
    # Per-third rates from the cumulative marks. Both conditions matter: a
    # handful of marks cannot show a trend, and neither can a write that
    # finished before the cache had a chance to fill.
    thirds = []
    if len(marks) >= 12 and elapsed >= MIN_TREND_S:
        for a, b in ((0, len(marks) // 3), (2 * len(marks) // 3, len(marks) - 1)):
            db = marks[b][0] - marks[a][0]
            dt = marks[b][1] - marks[a][1]
            thirds.append(db / dt if dt > 0 else 0.0)
    return {"bytes": written, "seconds": elapsed, "rate": overall,
            "opening": thirds[0] if thirds else None,
            "closing": thirds[1] if len(thirds) > 1 else None,
            "page_cache_not_bypassed": cached,
            "required": required}


def layer_disk(a, rep, required):
    print("\n\033[1m1. disk — sustained write to the capture volume\033[0m")
    if not os.path.isdir(a.volume):
        return rep.add(1, "volume", False, f"{a.volume} is not a directory")

    total = int(a.disk_gb * 1e9)
    usage = shutil.disk_usage(a.volume)
    free = usage.free
    # Leave headroom: filling a capture drive to the last byte is its own
    # failure mode, and this test is not the place to discover it.
    if free < total * 1.1:
        return rep.add(1, "free space", False,
                       f"{free / 1e9:,.0f} GB free, need ~{total * 1.1 / 1e9:,.0f} GB "
                       f"for a {a.disk_gb:g} GB test (use --disk-gb)")

    # Fullness is a separate concern from having room for the test. An SSD with
    # little spare area cannot sustain writes at all: it garbage-collects while
    # you write, and the rate becomes time-dependent. Observed on a boot volume
    # at 91%: the same test read 1,199 MB/s closing on one run and under
    # 448 MB/s on the one before it. Say so, rather than let it look like a
    # chain fault.
    frac_free = free / usage.total if usage.total else 1.0
    if frac_free < 0.15:
        print(f"        \033[33mnote\033[0m  volume is {100 * (1 - frac_free):.0f}% full "
              f"({free / 1e9:,.0f} of {usage.total / 1e9:,.0f} GB free).")
        print("              a nearly-full SSD garbage-collects while writing, so this")
        print("              number will be low and unrepeatable. Free space, or test")
        print("              the real capture drive.")

    path = os.path.join(a.volume, f".chain_check_{os.getpid()}.bin")
    print(f"        writing {a.disk_gb:g} GB, page cache bypassed...")
    try:
        r = disk_write(path, total, required)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)

    if r["page_cache_not_bypassed"]:
        rep.add(1, "page cache", False,
                "F_NOCACHE was refused — this number is partly RAM and "
                "does not predict a capture")
    ok = rep.add(1, "sustained write", r["rate"] >= required,
                 f"{mb(r['rate'])} over {r['bytes'] / 1e9:,.1f} GB "
                 f"(need {mb(required)})")
    if r["opening"] and r["closing"]:
        drop = 100.0 * (1.0 - r["closing"] / r["opening"])
        # The closing rate is the one a multi-hundred-GB capture actually
        # lives at; the average is flattered by an opening burst the capture
        # spends almost none of its time in. So judge on the closing rate,
        # and treat a steep drop that still clears the bar as information
        # rather than a fault -- most consumer NVMe does exactly this, and a
        # check that fails on healthy hardware trains people to ignore it.
        rep.add(1, "write trend", r["closing"] >= required,
                f"opening {mb(r['opening'])} -> closing {mb(r['closing'])}"
                + (f", {drop:.0f}% slower" if drop > 0 else "")
                + f" (need {mb(required)})")
        if r["closing"] < required:
            print("        the closing rate is below what a capture needs; the")
            print("        opening figure is SLC cache and will not last.")
        elif drop > 25.0:
            print(f"        normal SLC-cache falloff, and {r['closing'] / required:.1f}x "
                  "headroom remains at the closing rate.")
            print(f"        it is still falling at {a.disk_gb:g} GB, so re-run with "
                  "--disk-gb 100 before")
            print("        committing to a multi-hundred-GB capture.")
    elif ok:
        print("        too short to show a trend — raise --disk-gb before a long run")
    rep.disk = r
    return ok


# ── layer 2: usb ─────────────────────────────────────────────────────────────
SUMMARY = {
    "received": r"Num received samples:\s+(\d+)",
    "dropped": r"Num dropped samples:\s+(\d+)",
    "overruns": r"Num overruns detected:\s+(\d+)",
    "seq_rx": r"Num sequence errors \(Rx\):\s+(\d+)",
    "timeout_rx": r"Num timeouts \(Rx\):\s+(\d+)",
}


def parse_benchmark(out):
    got = {}
    for key, pat in SUMMARY.items():
        m = re.search(pat, out)
        got[key] = int(m.group(1)) if m else None
    return got


def benchmark_cmd(serial, rate, duration, ref):
    return [BENCHMARK,
            "--args", f"serial={serial},{stream_args()}",
            "--rx_rate", f"{rate:.0f}",
            # sc16 on both sides: the recorder does no format conversion, so
            # converting to fc32 here would add host work it never pays.
            "--rx_otw", "sc16", "--rx_cpu", "sc16",
            "--ref", ref,
            "--duration", f"{duration:.0f}"]


def run_benchmarks(serials, rate, duration, ref):
    """Run one benchmark_rate per radio at the same time, and collect each.

    Each one starts only when the radio before it is streaming. While UHD looks
    for its radio it briefly claims every B200 it finds, so two that open at the
    same moment can fail with a claim_interface error. The earlier ones run
    longer, so that all of them stream together for `duration`.
    """
    procs = []
    for i, s in enumerate(serials):
        secs = duration + OPEN_S * (len(serials) - 1 - i)
        p = subprocess.Popen(benchmark_cmd(s, rate, secs, ref),
                             stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        lines, streaming = [], threading.Event()
        t = threading.Thread(target=collect, args=(p, lines, streaming))
        t.start()
        procs.append((s, secs, p, t, lines))
        if i < len(serials) - 1:
            streaming.wait(60)
    out = {}
    for s, secs, p, t, lines in procs:
        t.join()
        p.wait()
        out[s] = parse_benchmark("".join(lines))
        out[s]["_raw"] = "".join(lines).strip().splitlines()[-12:]
        out[s]["_secs"] = secs
    return out


def collect(proc, lines, streaming):
    """Read a benchmark_rate's output; set `streaming` once samples flow."""
    for line in proc.stdout:
        lines.append(line)
        if "Testing receive rate" in line:
            streaming.set()
    streaming.set()             # it ended, or never got that far


def judge(rep, label, serial, res, rate, duration):
    if res.get("received") is None:
        tail = " / ".join(res.get("_raw", [])[-2:])[:90]
        rep.no_result = True
        return rep.add(2, label, False, f"benchmark_rate gave no summary: {tail}")
    got = res["received"] or 0
    achieved = got / duration * SC16_BYTES
    dropped = res["dropped"] or 0
    overruns = res["overruns"] or 0
    seq = res["seq_rx"] or 0
    timeouts = res["timeout_rx"] or 0
    frac = (dropped / got) if got else 1.0
    # Sequence errors and timeouts are transport integrity, never tolerated.
    # Drops are judged as a rate, with one stream-start overrun allowed.
    # A radio that stops early drops nothing, so check the amount too.
    enough = got >= MIN_RECEIVED_FRAC * rate * duration
    ok = (frac <= MAX_LOSS_FRAC and seq == 0 and timeouts == 0
          and overruns <= STARTUP_OVERRUNS and enough)
    ok = rep.add(2, label, ok,
                 f"{mb(achieved)}, {dropped:,} dropped of {got:,} "
                 f"({frac:.0e}), {overruns} overruns, {seq} seq errors"
                 + ("" if enough else f" — expected {rate * duration:,.0f} samples"))
    if ok and dropped:
        # Say what the loss amounts to, so a tolerated number is not mistaken
        # for a clean one.
        secs = dropped / rate
        lost = (f"{secs * 1e9:.0f} ns" if secs < 1e-6
                else f"{secs * 1e6:.0f} us" if secs < 1e-3
                else f"{secs * 1e3:.1f} ms")
        print(f"        {dropped:,} dropped = {lost} of a {duration:.0f} s "
              f"stream — one stream-start overrun,")
        print("        not the chain. Layer 3 is the one that has to be clean.")
    return ok


def layer_usb(a, rep, serials):
    print("\n\033[1m2. usb — radio to host, no disk\033[0m")
    if not os.path.exists(BENCHMARK):
        return rep.add(2, "benchmark_rate", False, f"not found at {BENCHMARK}")
    per_leg = a.rate * SC16_BYTES
    print(f"        each unit must carry {mb(per_leg)}; "
          f"both together {mb(per_leg * LEGS)}")

    ok = True
    for s in serials:
        res = run_benchmarks([s], a.rate, a.duration, a.ref)
        ok &= judge(rep, f"unit {s} alone", s, res[s], a.rate, a.duration)

    # The pair is the whole point. Two units that each pass alone and fail
    # together are sharing a controller, and nothing in a one-at-a-time test
    # can show it.
    if len(serials) > 1:
        res = run_benchmarks(serials, a.rate, a.duration, a.ref)
        for s in serials:
            ok &= judge(rep, f"unit {s} with both running", s, res[s],
                        a.rate, res[s]["_secs"])
    return ok


# ── layer 3: the real thing ──────────────────────────────────────────────────
def layer_full(a, rep, serials):
    print("\n\033[1m3. full — the real recorder, both legs to disk\033[0m")
    rec = os.path.join(HERE, "b200_coherent.py")
    if not os.path.exists(rec):
        return rep.add(3, "recorder", False, f"not found: {rec}")
    if not os.path.exists(UHD_PYTHON):
        return rep.add(3, "interpreter", False,
                       f"{UHD_PYTHON} missing (set UHD_PYTHON)")

    if len(serials) != LEGS:
        return rep.add(3, "radios", False,
                       f"the recorder needs exactly {LEGS}, got {len(serials)} "
                       f"(use --serials L1,L2)")

    out = os.path.join(a.volume, f".chain_check_rec_{os.getpid()}")
    cmd = [UHD_PYTHON, rec, "record",
           "--serials", ",".join(serials),
           "--mcr", f"{a.rate:.0f}",
           "--freqs", a.freqs,
           "--rates", f"{a.rate:.0f},{a.rate:.0f}",
           "--fmt", "sc16", "--autogain",
           "--duration", f"{a.duration:.0f}",
           "--allow-no-gga",
           "--out", out]
    print(f"        {a.duration:g} s at {a.rate / 1e6:g} Msps on both legs")
    try:
        p = subprocess.run(cmd, capture_output=True, text=True)
        meta_path = os.path.join(out, "run.json")
        if not os.path.exists(meta_path):
            tail = (p.stdout + p.stderr).strip().splitlines()[-3:]
            return rep.add(3, "capture", False,
                           "no run.json — " + " / ".join(tail)[:120])
        with open(meta_path) as fh:
            meta = json.load(fh)

        # The sidecar is written before streaming starts, so a recorder that
        # died still leaves one, with no loss counts in it. Only "complete"
        # means both legs are full length and aligned.
        status = meta.get("status")
        ok = rep.add(3, "capture", status == "complete", f"status {status}")
        if not ok:
            for line in (p.stdout + p.stderr).strip().splitlines()[-5:]:
                print(f"        | {line[:110]}")
        for leg in meta.get("legs", []):
            if leg.get("samples") is None:
                continue
            gaps = leg.get("gap_samples") or 0
            ovf = leg.get("overflows") or 0
            name = leg.get("leg", "?")
            # gap_samples, not file size: the recorder zero-fills drops to keep
            # the time base intact, so the file is always the right length.
            ok &= rep.add(3, f"leg {name}", gaps == 0 and ovf == 0,
                          f"{leg.get('samples', 0):,} samples, {ovf} overflows, "
                          f"{gaps:,} samples zero-filled")
            off_cpu = leg.get("max_off_cpu_ms")
            if off_cpu and off_cpu > 20:
                print(f"        leg {name} stalled off-CPU for {off_cpu:.0f} ms — "
                      "something else on this machine is competing")
        return ok
    finally:
        shutil.rmtree(out, ignore_errors=True)


# ── plumbing ─────────────────────────────────────────────────────────────────
def find_serials():
    if not os.path.exists(UHD_FIND):
        return []
    with contextlib.suppress(subprocess.SubprocessError, OSError):
        out = subprocess.run([UHD_FIND], capture_output=True, text=True,
                             timeout=60).stdout
        return re.findall(r"serial:\s*(\S+)", out)
    return []


def bench_busy():
    """Layers 2 and 3 drive the radios, so a live measurement must not be
    running -- and the reverse: someone reaching for this script mid-capture
    would otherwise wreck the capture they are debugging."""
    busy = []
    pat = "b200_coherent.py"
    with contextlib.suppress(subprocess.SubprocessError, OSError):
        if subprocess.run(["pgrep", "-f", pat],
                          capture_output=True).returncode == 0:
            busy.append(f"{pat} is running")
    return busy


def diagnose(rep, required):
    print("\n\033[1mdiagnosis\033[0m")
    d1 = rep.ok(1) if rep.ran(1) else None
    alone = all(r["ok"] for r in rep.rows if r["layer"] == 2 and "alone" in r["name"]) \
        if any(r["layer"] == 2 and "alone" in r["name"] for r in rep.rows) else None
    both = all(r["ok"] for r in rep.rows if r["layer"] == 2 and "both" in r["name"]) \
        if any(r["layer"] == 2 and "both" in r["name"] for r in rep.rows) else None
    d3 = rep.ok(3) if rep.ran(3) else None

    if d1 is False:
        print(f"  The capture volume cannot sustain {mb(required)} on its own.")
        print("  Nothing downstream can fix that. Faster drive, or a lower rate.")
    elif rep.no_result:
        print("  A radio test ended before it measured anything, so this says")
        print("  nothing about the rate. Read its message above, check that no")
        print("  other program has the radio open, and run this again.")
    elif alone and both is False:
        print("  Each radio is fine alone and they fail together: they are")
        print("  sharing USB bandwidth. Move one to a port on a different")
        print("  controller — not just a different socket on the same hub.")
    elif alone is False:
        print("  A radio drops data even with nothing else running and no disk")
        print("  involved. Suspect the cable or a USB 2 port before the host.")
    elif d1 and both and d3 is False:
        print("  Disk and USB are each fine but fail in combination, which is")
        print("  contention, not capacity. Check that Spotlight is off for the")
        print("  volume (sudo mdutil -i off) and that nothing else is writing.")
    elif d3:
        print(f"  The chain carries a capture at {mb(required)}.")
        if getattr(rep, "disk", None) and rep.disk.get("closing"):
            head = rep.disk["closing"] / required
            print(f"  Disk headroom at the closing rate: {head:.2f}x.")
    elif d1 and both and d3 is None:
        print(f"  Disk and USB both carry {mb(required)}. Layer 3 not run, so")
        print("  the production path itself is still unproven.")
    elif d1 and alone is None and d3 is None:
        print(f"  The volume alone carries {mb(required)}. Nothing else was")
        print("  tested, so USB and the production path remain unproven:")
        print("  re-run without --layers to measure them.")
    elif d1 is None and (both or alone):
        print("  USB carries the load. The capture volume was not tested, so")
        print("  whether it can absorb the stream is still unknown.")
    else:
        print("  Mixed result — read the rows above; the layer that failed")
        print("  first is the one to fix.")


def main():
    p = argparse.ArgumentParser(
        description="Measure whether this machine can sustain a capture.")
    p.add_argument("--volume", default=os.environ.get("VOLUME"),
                   help="capture drive to test (default: $VOLUME)")
    p.add_argument("--serials", help="serialL1,serialL2 (default: autodetect)")
    p.add_argument("--rate", type=float, default=56e6,
                   help="per-leg sample rate, sps (default 56e6)")
    p.add_argument("--duration", type=float, default=30.0,
                   help="seconds per radio test (default 30)")
    p.add_argument("--disk-gb", type=float, default=32.0, dest="disk_gb",
                   help="GB to write in layer 1 (default 32). Raise to 100+ "
                        "before committing to a multi-hundred-GB capture.")
    p.add_argument("--freqs", default="1584.5e6,1223e6",
                   help="centres for layer 3, Hz (default the production pair)")
    p.add_argument("--ref", default="internal",
                   choices=["internal", "external"],
                   help="reference for layer 2. Throughput does not depend on "
                        "it, so the default lets layers 1-2 run on a bench "
                        "with no GPSDO attached. Layer 3 needs the real clock.")
    p.add_argument("--layers", default="1,2,3",
                   help="which layers to run (default 1,2,3)")
    p.add_argument("--json", dest="json_out", help="write the results here")
    a = p.parse_args()

    want = {int(x) for x in a.layers.replace(" ", "").split(",") if x}
    required = a.rate * SC16_BYTES * LEGS

    print(f"chain_check — {a.rate / 1e6:g} Msps sc16 on {LEGS} legs "
          f"= {mb(required)} sustained")

    if not a.volume and want & {1, 3}:
        sys.exit("no capture volume: pass --volume or export VOLUME")

    serials = []
    if want & {2, 3}:
        serials = ([s.strip() for s in a.serials.split(",") if s.strip()]
                   if a.serials else find_serials())
        if not serials:
            sys.exit("no B200 found: attach the radios, or pass --serials")
        if len(serials) < LEGS:
            print(f"\033[33mnote\033[0m  only {len(serials)} radio(s) found; "
                  "the both-at-once test needs two and will be skipped")
        busy = bench_busy()
        if busy:
            sys.exit("bench is busy (" + ", ".join(busy) + ") — layers 2 and 3 "
                     "drive the radios, and running now would disturb it")

    rep = Report()
    if 1 in want:
        layer_disk(a, rep, required)
    if 2 in want:
        layer_usb(a, rep, serials)
    if 3 in want:
        layer_full(a, rep, serials)

    diagnose(rep, required)

    passed = sum(1 for r in rep.rows if r["ok"])
    failed = len(rep.rows) - passed
    print(f"\n  {passed} ok, {failed} failed")

    if a.json_out:
        with open(a.json_out, "w") as fh:
            json.dump({"required_bytes_per_s": required,
                       "rate_sps": a.rate, "rows": rep.rows,
                       "disk": getattr(rep, "disk", None)}, fh, indent=2)
        print(f"  wrote {a.json_out}")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # The temp files are removed in each layer's finally, so an interrupt
        # does not leave tens of GB on the capture drive.
        sys.exit("\ninterrupted")
