#!/opt/local/bin/python3.10
"""
b200_coherent.py — PPS-coherent dual-USRP B200 GNSS recorder

Why this exists: two independent rx_samples_* processes CANNOT start on a
common PPS edge. Any start skew between the L1 and L2 legs is baked into the
recording as an inter-band range bias of c x skew (1 ms ~ 300 km) — silently
fatal to dual-frequency processing. This tool opens BOTH B200s in
ONE process, disciplines them to the shared external 10 MHz + 1PPS, sets both
device clocks on the SAME PPS edge, and starts both streams at one absolute
device-time instant.

Subcommands
-----------
  probe    verify external ref + PPS lock on both units
  record   timed dual-band capture -> raw files + JSON sidecar

Examples
--------
  python3 b200_coherent.py probe  --serials AAAA,BBBB --mcr 56e6

  python3 b200_coherent.py record --serials AAAA,BBBB --mcr 56e6 \
      --freqs 1584.5e6,1223e6 --rates 56e6,56e6 --autogain \
      --fmt sc16 --duration 600 --out /Volumes/GNSS-DATA/capture1

Requires: UHD Python API (apt install python3-uhd), numpy.
"""

import argparse
import ctypes
import gc
import json
import os
import queue
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np

try:
    import uhd
except ImportError:
    sys.exit("UHD Python API required:  sudo apt install python3-uhd  (or pip install uhd)")

# Optional: correction capture alongside the RF. Kept optional so an RF-only
# run never needs the NTRIP/serial plumbing to be present.
try:
    import corrections
except ImportError:
    corrections = None

# Byte-size stand-in dtypes: the UHD Python streamer takes nsamps from the
# buffer's trailing dimension and bytes-per-sample from the CPU format, so a
# dtype whose itemsize matches the sample size is what matters.
#   sc16 = 4 B/sample -> uint32 ; sc8 = 2 B/sample -> uint16
FMTS = {"sc16": (np.uint32, 4, np.int16), "sc8": (np.uint16, 2, np.int8)}
CHUNK = 1 << 20          # samples per recv() call (4 MiB at sc16)
# USB transport frames per direction. 1024 is the measured maximum on this
# host; 2048 fails with LIBUSB_ERROR_OTHER at stream creation. At
# 56 Msps sc16 this is ~75 ms of tolerance to a thread stall (37 ms at 512).
NFRAMES = 1024
LEG = ("L1", "L2")


def open_locked_aligned(serials, mcr, attempts=4, extra_args=""):
    """Open both radios, confirm lock, and align them -- retrying from scratch.

    A one-tick PPS split is NOT a cabling fault and cannot be re-armed away.
    Measured over 40 fresh sessions: 10% split by exactly one tick, and the
    rate was identical with the 1PPS cables deliberately mismatched (50/0 cm)
    and matched (50/50 cm). The cause is the two units' clock PLLs coming up
    at slightly different phases -- roughly 1.8 ns apart, about 10% of a
    17.86 ns tick -- so the PPS edge lands between them one run in ten.

    Everything is locked to one reference, so within a session that phase
    relationship is FIXED: re-issuing set_time_next_pps gives the identical
    result every time. Only closing and re-opening the devices re-rolls it,
    which is what this does. At 10% per attempt, 4 attempts fail about once
    in 10,000 runs.
    """
    for attempt in range(1, attempts + 1):
        usrps, ser = open_usrps(serials, mcr, extra_args)
        if not check_locks(usrps):
            sys.exit("FATAL: external reference not locked on both units.")
        if align_time(usrps, fatal=(attempt == attempts)):
            if attempt > 1:
                print(f"[time] aligned on attempt {attempt} of {attempts}")
            return usrps, ser
        print(f"[time] attempt {attempt} of {attempts} was not aligned — "
              f"re-opening the radios to re-roll the PLL phase")
        del usrps
        gc.collect()
        time.sleep(1.0)
    sys.exit(1)          # align_time already exited on the last attempt


def check_decimation(rates, mcr):
    """Refuse rate/mcr combinations that would skew one leg against the other.

    Two ways to get skew, both measured on real hardware:
      - a non-integer mcr/rate makes UHD pick some nearby achievable rate, and
        the legs then run different DDC filter chains (56/24 and 56/48 gave a
        steady 1250 ns offset, 375 m of range bias);
      - unequal rates decimate differently even when both divide evenly, and
        the resulting offset changed between sessions (479 ns once, 1458 ns
        the next), so it cannot be corrected out with a constant.
    """
    bad = []
    for ch, r in enumerate(rates):
        d = mcr / r
        if d < 1 or abs(d - round(d)) > 1e-9:
            bad.append(f"{LEG[ch]}: mcr {mcr/1e6:g} / rate {r/1e6:g} = "
                       f"{d:.4f}, not a whole number")
    if rates[0] != rates[1]:
        bad.append(f"the two rates differ ({rates[0]/1e6:g} and "
                   f"{rates[1]/1e6:g} Msps)")
    if bad:
        print("[cfg] REFUSING these sample rates:")
        for b in bad:
            print(f"[cfg]   {b}")
        print("[cfg] The two legs would pass through different filter chains "
              "and end up offset")
        print("[cfg] by hundreds of ns, which nothing can correct afterwards.")
        print(f"[cfg] Pass matching values, e.g. --mcr {mcr/1e6:g}e6 "
              f"--rates {mcr/1e6:g}e6,{mcr/1e6:g}e6")
        sys.exit(1)


def parse_list(s, cast=float, n=2):
    v = [cast(x) for x in s.split(",")]
    if len(v) == 1:
        v = v * n
    if len(v) != n:
        sys.exit(f"expected {n} comma-separated values, got: {s}")
    return v


# ── device bring-up ──────────────────────────────────────────────────────────
# NOTE (found on real hardware, 2 x B200): UHD's indexed multi-device args
# (serial0=,serial1=...) do NOT combine two independent USB B200 units into
# one multi-mboard session -- that convention is only demonstrated/supported
# for network-addressed chassis (addr0=,addr1=... on N-series/X-series, which
# link over Ethernet). Confirmed directly: `uhd_usrp_probe --args=
# "serial0=X,serial1=Y"` -- pure C++ tool, no Python involved -- also only
# resolves ONE motherboard. B200/B210 have no native multi-unit link (unlike
# N210's MIMO cable), so each unit is opened SEPARATELY here and coherence is
# established at the application level via a shared external 10 MHz + PPS
# (from a GPSDO through a distribution amplifier) rather than via one
# combined UHD session.
def open_usrps(serials, mcr, extra_args=""):
    """Open both radios. extra_args is appended to each unit's device args;
    the player uses it to size the transmit buffers."""
    s = serials.split(",")
    if len(s) != 2:
        sys.exit("--serials needs exactly two comma-separated serials (L1,L2)")
    usrps = []
    for serial in s:
        # recv_frame_size/num_recv_frames raise the B200's USB transfer buffering from UHD's stock
        # ~128 KB (8176 B x 16 frames -- drains in <1 ms at 192 MB/s).
        # Two-tier buffering model, one tier per stall location:
        #   - this USB frame ring absorbs stalls in the RECEIVER thread (GIL
        #     handoffs, scheduler descheduling): while rx_receiver isn't in
        #     recv(), arriving samples land only here;
        #   - the Python buffer-pool/queue (see cmd_record) absorbs stalls in
        #     the WRITER thread (slow disk moments).
        # History on real hardware: 16 frames -> heavy overflow; 64 frames
        # (~1 MB ~= 5.4 ms at L2's 192 MB/s) -> rare residual overflow (4 in
        # 900 s) -- consistent with occasional receiver-side delays exceeding
        # that 5.4 ms window. 512 frames ~= 8.4 MB ~= 43 ms of receiver-side
        # tolerance (~17 MB RAM total across both units). If a device open
        # ever misbehaves, halve stepwise (512/256) rather than reverting to 64.
        #
        # MEASURED CEILING on this host (B200/USB3/macOS/UHD 3.15): 1024 frames
        # is the maximum. 2048 fails with "usb rx6 submit failed:
        # LIBUSB_ERROR_OTHER" as a RuntimeError at stream creation.
        # So 1024 it is, and it is worth taking: it doubles the tolerance from
        # 37 ms to 75 ms at 56 Msps sc16 (verified 56.00 Msps, 0 overflows).
        args = (f"serial={serial},master_clock_rate={mcr:g},"
                f"recv_frame_size=16360,num_recv_frames={NFRAMES}{extra_args}")
        print(f"[dev] opening MultiUSRP({args})")
        u = uhd.usrp.MultiUSRP(args)
        if u.get_num_mboards() != 1:
            sys.exit(f"expected 1 motherboard for serial={serial}, found {u.get_num_mboards()}")
        u.set_clock_source("external", 0)
        u.set_time_source("external", 0)
        usrps.append(u)
    return usrps, s


def check_locks(usrps, wait=8.0):
    """Both units must report ref_locked on the external 10 MHz."""
    ok = True
    for i, u in enumerate(usrps):
        t0 = time.time()
        locked = False
        while time.time() - t0 < wait:
            try:
                locked = u.get_mboard_sensor("ref_locked", 0).to_bool()
            except RuntimeError:
                locked = False
            if locked:
                break
            time.sleep(0.3)
        print(f"[lock] unit {i} ({LEG[i]}): ref_locked = {locked}")
        ok &= locked
    return ok


def last_pps(usrps):
    """Both units' last-PPS times, read inside one PPS interval.

    The reads are sequential, so an edge can fall between them and make two
    aligned units look a second apart. Re-read until unit 0 is unchanged.
    """
    def read(u):
        return u.get_time_last_pps(0).get_real_secs()
    for _ in range(5):
        first = read(usrps[0])
        pps = [first] + [read(u) for u in usrps[1:]]
        if read(usrps[0]) == first:
            break
    return pps


def wait_for_pps(usrps, timeout=2.5):
    """Return once EVERY unit has seen a PPS edge; exit if one never does.

    A unit with no 1PPS keeps its old last-PPS value and never latches the new
    time. That stale value can equal the other unit's, so comparing the two
    is not enough: a disconnected PPS cable would pass as "aligned".
    """
    start = [u.get_time_last_pps(0).get_real_secs() for u in usrps]
    seen = [False] * len(usrps)
    t_end = time.time() + timeout
    while not all(seen) and time.time() < t_end:
        for i, u in enumerate(usrps):
            if not seen[i]:
                seen[i] = u.get_time_last_pps(0).get_real_secs() != start[i]
        time.sleep(0.01)
    dead = [f"unit {i} ({LEG[i]})" for i, ok in enumerate(seen) if not ok]
    if dead:
        sys.exit(f"[time] FATAL: no 1PPS on {' and '.join(dead)}. Check the "
                 f"GPSDO's 1PPS output and the cable to PPS IN.")


def align_time(usrps, fatal=True):
    """Set both device clocks to t=0 on the SAME PPS edge, then verify.

    set_time_unknown_pps() would be the obvious call, but it blocks for 1-2 s
    per unit and holds the Python GIL throughout, so two units never share an
    edge even from separate threads (measured: exactly 2.0 s apart).

    set_time_next_pps() only arms a register to latch at the next edge and
    returns at once. Arming right after an edge leaves ~1 s before the next
    one, so both units are armed well before it arrives.
    """
    wait_for_pps(usrps)
    for u in usrps:
        u.set_time_next_pps(uhd.types.TimeSpec(0.0))
    time.sleep(1.3)                      # let the armed edge pass
    pps = last_pps(usrps)
    now = [u.get_time_now(0).get_real_secs() for u in usrps]
    print(f"[time] last-PPS: {pps[0]:.6f} / {pps[1]:.6f}   now: {now[0]:.3f} / {now[1]:.3f}")
    # The counters are quantised to master-clock ticks, so a same-tick latch
    # reads EXACTLY 0 and any real difference is at least one whole tick
    # (17.86 ns = 5.35 m of range bias at 56 MHz). The first-sample check
    # after the capture cannot catch this: it compares commanded times, which
    # are identical by construction. This is the only place it shows.
    tick = 1.0 / usrps[0].get_master_clock_rate()
    d = abs(pps[0] - pps[1])
    if d > 0.5 * tick:
        print(f"[time] {'FATAL' if fatal else 'NOT ALIGNED'}: latched PPS "
              f"counters differ by {d*1e9:.1f} ns = {d/tick:.2f} master-clock "
              f"ticks ({d*2.998e8:.2f} m of inter-band range bias)")
        if fatal:
            print("[time] Most likely the 1PPS edge lands on a sample-clock "
                  "boundary, so the two units")
            print("[time] latch different ticks. Remedies, in order:")
            print("[time]   1. Re-run. Each unit's clock PLL comes up at a "
                  "different phase.")
            print("[time]   2. Use MATCHED 1PPS cables, then add equal extra "
                  "length to BOTH.")
            print("[time]   3. If it persists, buffer the 1PPS rather than "
                  "splitting it passively.")
            sys.exit(1)
        return False
    return True


def adc_levels(buf_view):
    """RMS and peak of an integer sample buffer (I/Q interleaved view), in dBFS."""
    x = buf_view.astype(np.float32)
    fs = 32767.0 if buf_view.dtype == np.int16 else 127.0
    rms = 20 * np.log10(max(np.sqrt(np.mean(x * x)), 1e-9) / fs)
    peak = 20 * np.log10(max(np.max(np.abs(x)), 1e-9) / fs)
    return rms, peak


def headroom(buf_view, label):
    """Report ADC utilisation of an integer sample buffer (I/Q interleaved view)."""
    rms, peak = adc_levels(buf_view)
    flag = ""
    if peak > -3:
        flag = "  << CLIPPING RISK — reduce gain"
    elif rms < -40:
        flag = "  << very low — raise gain"
    print(f"[adc] {label}: RMS {rms:5.1f} dBFS, peak {peak:5.1f} dBFS{flag}")


# ── autogain ─────────────────────────────────────────────────────────────────
# Empirically-grounded targets (this session, real hardware): both legs landed
# comfortably clean at RMS between -34.6 and -37.3 dBFS with no headroom
# warnings; headroom()'s own thresholds flag "very low" below -40 dBFS and
# "clipping risk" above -3 dBFS peak. target_rms_db sits 5 dB above the "very
# low" floor (matches what worked manually); peak_ceiling_db keeps 3 dB of
# margin below the "clipping risk" flag so autogain never lands right on top
# of it.
def find_gain(usrp, leg,
              gmin=0.0, gmax=76.0, step=2.0,
              target_rms_db=-35.0, peak_ceiling_db=-6.0,
              probe_samples=200_000):
    """Ramp RX gain up from gmin, measuring ADC level at each step on a
    short-lived streamer, and stop as soon as RMS clears target_rms_db (or
    back off one step if peak approaches peak_ceiling_db first). Returns the
    chosen gain in dB. Runs before align_time()/the real synchronized start,
    so timing precision doesn't matter for this probe -- it's sequential,
    one leg at a time, not part of the coherent dual-leg capture. Always
    probes in sc16 regardless of the recording's own --fmt: ADC level is a
    property of the analog front end, not the wire/cpu format chosen for the
    actual capture, so the probe doesn't need to (and shouldn't) vary with it.
    """
    sa = uhd.usrp.StreamArgs("sc16", "sc16")
    sa.channels = [0]
    rx = usrp.get_rx_stream(sa)
    md = uhd.types.RXMetadata()
    buf = np.empty((1, probe_samples), dtype=np.uint32)

    chosen = gmax
    g = gmin
    hit_target = False
    while g <= gmax:
        usrp.set_rx_gain(g, 0)
        time.sleep(0.05)                        # let the gain change settle

        # FINITE burst per step. A free-running continuous stream is wrong here:
        # with num_recv_frames=512 the transport holds ~8.4 MB (~2.1 M samples)
        # in flight, so a 200 k-sample read returns data captured ~10 gain steps
        # ago -- the sweep then measures a stale gain and picks the wrong value
        # (observed on hardware: RMS flat for 5 consecutive 2 dB steps, and
        # non-monotonic). It also overflows continuously while the sweep sleeps.
        # num_done delivers exactly what we ask for and leaves nothing buffered,
        # so every step measures the gain it just set.
        cmd = uhd.types.StreamCMD(uhd.types.StreamMode.num_done)
        cmd.num_samps = probe_samples
        cmd.stream_now = True
        rx.issue_stream_cmd(cmd)

        measured, total = None, 0
        while total < probe_samples:
            n = rx.recv(buf, md, 1.0)
            if n <= 0:
                break
            if measured is None:                # measure the first packet...
                measured = adc_levels(buf[0, :n].view(np.int16))
            total += n                          # ...but drain the whole burst

        if measured is not None:
            rms_db, peak_db = measured
            print(f"[autogain] {leg}: trying {g:4.0f} dB -> RMS {rms_db:5.1f} dBFS, "
                  f"peak {peak_db:5.1f} dBFS")
            if peak_db > peak_ceiling_db:
                chosen = max(gmin, g - step)
                hit_target = True
                break
            if rms_db >= target_rms_db:
                chosen = g
                hit_target = True
                break
        else:
            print(f"[autogain] {leg}: no samples at {g:.0f} dB (timeout) — continuing sweep")
        g += step

    if not hit_target:
        print(f"[autogain] {leg}: WARNING — swept to {gmax:.0f} dB without clearing "
              f"{target_rms_db:.0f} dBFS; signal may be very weak. Using max gain.")
    print(f"[autogain] {leg}: selected {chosen:.0f} dB")
    return chosen


# ── probe ────────────────────────────────────────────────────────────────────
def cmd_probe(a):
    # The same bring-up `record` uses, retries included: about 1 session in 10
    # splits by one tick on a healthy rig, and must not read as a fault.
    open_locked_aligned(a.serials, a.mcr)
    print("\nPROBE: PASS — both B200s locked to external 10 MHz, "
          "1PPS present on both and aligned.")


# ── record ───────────────────────────────────────────────────────────────────
# Acquisition (rx_receiver) and disk I/O (rx_writer) run as SEPARATE threads
# per leg, connected by a queue of PRE-ALLOCATED buffers recycled through a
# pool -- zero-copy, zero steady-state allocation:
#   pool -> rx_receiver (recv() lands directly in the pooled buffer)
#        -> q -> rx_writer (tofile) -> back to pool.
# Why the split (real hardware, 2026-08): 300 s clean but 900 s produced a few
# overflows -- rare-stall signature; recv()-then-write() in one thread lets a
# single slow write delay the next recv(). Why the pool (vs. the earlier
# .copy() handoff): copy() cost a full 4 MiB memcpy per chunk (~276 MB/s of
# pointless memory traffic in the receiver's hot path) plus mmap/munmap and
# page-fault churn on every fresh allocation. NB: this is allocator/copy
# overhead, NOT cyclic-GC pressure -- numpy arrays aren't GC-tracked -- so a
# "GC pause" framing would be wrong; the fix is the same either way.
# Backpressure: the pool is the single bound (q is unbounded). When the writer
# falls ~queue_depth chunks behind, the pool runs dry and the receiver waits --
# at that point the USB frame ring (see open_usrps) is the remaining slack.
_QOS_USER_INTERACTIVE = 0x21
_pthread_set_qos = None


def raise_qos():
    """Mark the calling thread user-interactive on macOS. Best effort.

    At 56 Msps the USB buffer lasts ~75 ms (sc16). A streaming thread that
    is not scheduled for longer than that loses samples. On this rig the
    stalls came from the host, not the radios -- e.g. 0.4 s after a Touch ID
    unlock, when macOS promotes waking foreground apps to exactly this QoS
    and they preempt threads left at the default.

    It must be called from each thread that needs it: on macOS a thread
    started from Python does NOT inherit its creator's QoS (measured). It is
    also called on the main thread before the radios open, in case UHD's own
    threads -- which Python cannot reach -- inherit from it.
    Set B200_DEFAULT_QOS=1 to skip it, e.g. to A/B its effect.
    """
    global _pthread_set_qos
    if sys.platform != "darwin" or os.environ.get("B200_DEFAULT_QOS"):
        return False
    try:
        if _pthread_set_qos is None:
            f = ctypes.CDLL("/usr/lib/libSystem.B.dylib").pthread_set_qos_class_self_np
            f.argtypes = [ctypes.c_uint, ctypes.c_int]
            f.restype = ctypes.c_int
            _pthread_set_qos = f
        return _pthread_set_qos(_QOS_USER_INTERACTIVE, 0) == 0
    except Exception:
        return False


def rx_receiver(rx, q, pool, n_total, leg, rate, stop_evt, result,
                first_timeout=5.0):
    """Pull samples, and ZERO-FILL any gap the device reports.

    Why gap-fill matters here specifically: without it, dropped samples are
    simply absent from the file, so every subsequent sample sits earlier in
    time than it was actually captured. For GNSS that is not a cosmetic
    blemish -- pseudorange and carrier phase ARE timing measurements, so a
    permanent time shift makes satellites appear to jump and destroys any
    cm-level work downstream. UHD stamps each packet with device time, so a
    discontinuity is detectable: compare each packet's time_spec against where
    the previous packet should have ended, and insert exactly the missing
    number of zero samples. The result is a brief dead-air dropout (receiver
    loses lock and re-acquires) instead of a corrupted time base, and the file
    stays sample-for-sample aligned with the device clock. Gap positions are
    recorded in run.json so post-processing can mask them.

    File index 0 is the first packet's own timestamp. On a healthy start that
    is a few samples after the commanded time (7 at 56 Msps), the same on both
    legs; cmd_record compares the two afterwards.
    """
    raise_qos()
    md = uhd.types.RXMetadata()
    got = overflows = 0
    gaps = []
    first_ts = None
    expected_ts = None     # device time the next sample should carry
    _tprev = None          # wall time recv() last returned, for off-CPU timing
    try:
        while got < n_total and not stop_evt.is_set():
            try:
                buf = pool.get(timeout=2.0)   # timeout: re-check stop_evt if starved
            except queue.Empty:
                continue
            # Time OUTSIDE recv() while samples are arriving means this
            # thread was not running: the OS descheduled it and the USB frame
            # ring drains meanwhile. Time INSIDE recv() is just waiting for
            # data. Overflow counts alone cannot separate an OS stall from a
            # USB or disk problem.
            _ta = time.perf_counter()
            if _tprev is not None:
                _gap = _ta - _tprev
                if _gap > result.get(f"{leg}_max_off_cpu", 0.0):
                    result[f"{leg}_max_off_cpu"] = _gap
                    result[f"{leg}_max_off_cpu_at"] = got / rate
            n = rx.recv(buf, md, first_timeout if _tprev is None else 5.0)
            _tprev = time.perf_counter()
            if md.error_code == uhd.types.RXMetadataErrorCode.overflow:
                overflows += 1
                result[f"{leg}_overflows"] = overflows     # live status line
            elif md.error_code == uhd.types.RXMetadataErrorCode.timeout:
                print(f"\n[{leg}] recv timeout — aborting leg")
                pool.put(buf)
                break
            elif md.error_code != uhd.types.RXMetadataErrorCode.none:
                print(f"\n[{leg}] stream error: {md.strerror()}")
                pool.put(buf)
                break
            if n:
                if md.has_time_spec:
                    ts = md.time_spec.get_real_secs()
                    if first_ts is None:
                        first_ts = ts
                        result[f"{leg}_first_ts"] = ts
                    elif expected_ts is not None:
                        missing = int(round((ts - expected_ts) * rate))
                        missing = min(missing, n_total - got)
                        if missing > 0:
                            q.put(("gap", missing))
                            gaps.append({"at_sample": got, "n_samples": missing})
                            got += missing
                    expected_ts = ts + n / rate
                if got + n > n_total:      # trim: land on exactly n_total samples
                    n = n_total - got
                if n > 0:
                    q.put(("data", buf, n))   # zero-copy: writer recycles buf
                    got += n
                else:
                    pool.put(buf)
            else:
                pool.put(buf)
    finally:
        q.put(None)   # sentinel: guaranteed even if this thread errors out
        result[f"{leg}_samples"] = got
        result[f"{leg}_overflows"] = overflows
        result[f"{leg}_gaps"] = gaps


def rx_writer(path, q, pool, view_dtype, np_dtype, leg, result=None,
              stop_evt=None):
    raise_qos()
    first = True
    zeros = None
    try:
      with open(path, "wb") as f:
        while True:
            item = q.get()
            if item is None:
                break
            if item[0] == "gap":
                if zeros is None:
                    zeros = np.zeros(CHUNK, dtype=np_dtype)
                remaining = item[1]
                while remaining > 0:
                    k = min(remaining, CHUNK)
                    zeros[:k].tofile(f)
                    remaining -= k
                continue
            buf, n = item[1], item[2]
            if first:
                headroom(buf[0, : min(n, 262144)].view(view_dtype), leg)
                first = False
            buf[0, :n].tofile(f)
            pool.put(buf)           # recycle for the receiver
    except Exception as exc:
        if result is not None:
            result[f"{leg}_writer_error"] = f"{type(exc).__name__}: {exc}"
        print(f"\n*** FATAL: {leg} writer died: {type(exc).__name__}: {exc}")
        if isinstance(exc, OSError) and getattr(exc, "errno", None) == 28:
            print("*** The capture volume is FULL. Nothing more can be written.")
        print("*** Stopping the capture — continuing would produce a file that "
              "looks complete")
        print("*** but is not.")
        if stop_evt is not None:
            stop_evt.set()


MAX_LEG_OFFSET_NS = 2.0      # one sample at 56 Msps is 17.86 ns


def capture_status(result, n_total, interrupted=False, undrained=(),
                   offset_ns=None):
    """One word for run.json. "complete" means full length AND aligned."""
    if undrained or any(result.get(f"{l}_writer_error") for l in LEG):
        return "FAILED-writer"
    if any(result.get(f"{l}_samples", 0) < n_total for l in LEG):
        return "interrupted" if interrupted else "incomplete"
    if offset_ns is None or abs(offset_ns) > MAX_LEG_OFFSET_NS:
        return "misaligned"
    return "complete"


def open_corrections(a):
    """Connect the correction stream BEFORE the radios are armed.

    Proving the GGA source can take 30 s and a login can fail. Once the radios
    are armed they start streaming --lead seconds later whether or not anyone
    is reading, so all of this has to be settled first.
    Returns (gga_source, connected_client).
    """
    if corrections is None:
        sys.exit("--ntrip needs corrections.py alongside this script")
    try:
        corr_src = corrections.make_gga_source(a.gga)
    except Exception as exc:
        sys.exit(f"--gga: {exc}")
    if corr_src is None:
        print("[corr] WARNING: no --gga given. Localized (VRS/NEAR) "
              "mountpoints stream NOTHING without a periodic GGA.")
    elif not isinstance(corr_src, corrections.StaticGga):
        # A LIVE GGA source must be proven before the capture starts. If it
        # never yields a sentence, a NEAR/localized mountpoint streams
        # NOTHING and the drive produces an empty corrections log -- with no
        # symptom until you get home. 30 s is generous for a receiver that
        # already has a fix.
        #
        # Most common cause: a tool that configured the receiver earlier
        # switched its NMEA output off (CFG_USBOUTPROT_NMEA=0 on u-blox).
        # That is RAM-layer so a power cycle restores it, but until then
        # the receiver emits no GGA at all.
        print("[corr] verifying the live GGA source produces a sentence...")
        got = None
        t_gga = time.time()
        while time.time() - t_gga < a.gga_timeout:
            got = corr_src.get()
            if got:
                break
            time.sleep(0.5)
        if got:
            txt = got.decode("ascii", "ignore").strip()
            f = txt.split(",")
            pos = (f"lat {f[2]}{f[3]} lon {f[4]}{f[5]} fix-quality {f[6]} "
                   f"sats {f[7]}") if len(f) > 7 else txt[:60]
            print(f"[corr] GGA OK after {time.time()-t_gga:.1f}s: {pos}")
            if len(f) > 6 and f[6] in ("0", ""):
                print("[corr] WARNING: GGA fix-quality is 0 (no fix). The "
                      "caster will get a position of")
                print("[corr]          0,0 and a localized mountpoint may "
                      "stream nothing useful.")
        else:
            msg = (f"[corr] FATAL: no GGA from {corr_src.kind} in "
                     f"{a.gga_timeout:.0f}s.\n"
                     f"       A localized (NEAR) mountpoint streams NOTHING "
                     f"without a periodic GGA,\n"
                     f"       so this capture would record RF with an empty "
                     f"corrections log.\n"
                     f"       Check, in order:\n"
                     f"         1. NMEA output is ENABLED on that receiver "
                     f"(CFG_*OUTPROT_NMEA=1).\n"
                     f"            Other tools may have disabled it; a "
                     f"power cycle restores it.\n"
                     f"         2. the receiver has a fix and is emitting "
                     f"GGA (not just RMC/VTG).\n"
                     f"         3. the baud matches — use "
                     f"--gga serial:PORT:460800 to be explicit.\n"
                     f"       Override with --allow-no-gga if you really "
                     f"want RF only.")
            if a.allow_no_gga:
                print(msg.replace("FATAL", "WARNING"))
                print("[corr] --allow-no-gga given, continuing anyway")
            else:
                sys.exit(msg)
    if isinstance(corr_src, corrections.StaticGga):
        print("[corr] NOTE: static GGA. Fine on a bench; on a DRIVE the caster "
              "keeps serving the start point (for NEAR-RTCM that parks the VRS "
              "base and the baseline grows) — prefer --gga serial:<port>.")
    try:
        cli = corrections.NtripClient(a.ntrip, gga_source=corr_src).connect()
    except (OSError, ValueError) as exc:
        sys.exit(f"[corr] FATAL: cannot open the correction stream: {exc}\n"
                 f"       Fix it, or drop --ntrip to record RF only.")
    return corr_src, cli


def cmd_record(a):
    freqs = parse_list(a.freqs)
    rates = parse_list(a.rates)
    gains = parse_list(a.gains)
    np_dtype, bps, view_dtype = FMTS[a.fmt]
    check_decimation(rates, a.mcr)
    if a.duration <= 0 or a.lead <= 0:
        sys.exit("--duration and --lead must be positive")
    if os.path.exists(os.path.join(a.out, "run.json")):
        sys.exit(f"[out] REFUSING: {a.out} already holds a capture. "
                 f"Choose another --out.")
    os.makedirs(a.out, exist_ok=True)

    need = int(sum(r * a.duration for r in rates) * bps)
    try:
        free = __import__("shutil").disk_usage(a.out).free
        print(f"[disk] need {need/2**30:.0f} GiB for {a.duration:g} s at "
              f"{'+'.join(f'{r/1e6:g}' for r in rates)} Msps {a.fmt}; "
              f"{free/2**30:.0f} GiB free")
        if free < need * 1.02:                  # 2% for the sidecar and slack
            sys.exit(f"[disk] REFUSING to start: {free/2**30:.0f} GiB free but "
                     f"{need/2**30:.0f} GiB needed.\n"
                     f"       Short by {(need*1.02-free)/2**30:.0f} GiB. Free "
                     f"space or shorten --duration to "
                     f"{int(a.duration*free/(need*1.05))} s.\n"
                     f"       A full volume shows up as "
                     f"'1048576 requested and 0 written' from a writer thread\n"
                     f"       mid-capture, which is far harder to read than "
                     f"this message.")
    except OSError as exc:
        print(f"[disk] could not check free space on {a.out}: {exc}")

    usrps, serials = open_locked_aligned(a.serials, a.mcr)
    for ch in range(2):
        usrps[ch].set_rx_rate(rates[ch], 0)
        got_rate = usrps[ch].get_rx_rate(0)
        if abs(got_rate - rates[ch]) > 1:
            sys.exit(f"[cfg] {LEG[ch]}: asked for {rates[ch]/1e6:g} Msps, UHD "
                     f"set {got_rate/1e6:g}. Pick a rate the radio supports.")
        usrps[ch].set_rx_freq(uhd.types.TuneRequest(freqs[ch]), 0)
        usrps[ch].set_rx_bandwidth(rates[ch], 0)
        usrps[ch].set_rx_antenna(a.ant, 0)
        if a.autogain:
            gains[ch] = find_gain(usrps[ch], LEG[ch])
        usrps[ch].set_rx_gain(gains[ch], 0)
        tag = " (autogain)" if a.autogain else ""
        print(f"[cfg] {LEG[ch]}: {usrps[ch].get_rx_freq(0)/1e6:.3f} MHz @ "
              f"{usrps[ch].get_rx_rate(0)/1e6:.3f} Msps, gain {usrps[ch].get_rx_gain(0):.0f} dB{tag}")
    align_time(usrps)

    streamers = []
    for ch in range(2):
        sa = uhd.usrp.StreamArgs(a.fmt, a.fmt)      # cpu = wire = sc16|sc8
        sa.channels = [0]
        streamers.append(usrps[ch].get_rx_stream(sa))

    corr_src = corr_cli = None
    if a.ntrip:
        corr_src, corr_cli = open_corrections(a)

    t0 = usrps[0].get_time_now(0).get_real_secs() + a.lead
    cmd = uhd.types.StreamCMD(uhd.types.StreamMode.start_cont)
    cmd.stream_now = False
    cmd.time_spec = uhd.types.TimeSpec(t0)
    for rx in streamers:
        rx.issue_stream_cmd(cmd)
    utc_arm = datetime.now(timezone.utc)
    # Pair host UTC with device time at the SAME instant. Without this pairing
    # the sidecar can't express when (in host time) the first RF sample was
    # taken, and aligning the correction log to the RF becomes guesswork about
    # what --lead was set to.
    dev_t_at_arm = usrps[0].get_time_now(0).get_real_secs()
    print(f"[arm] both legs start at device t = {t0:.6f} s  (~{a.lead:.1f} s from now)")
    print(f"[arm] host UTC at arm: {utc_arm.isoformat()}")

    # Corrections captured IN THIS PROCESS, armed at the same instant as the RF.
    # Running them together is the whole point: they must come from one drive
    # and share a start, and a separate terminal is one more thing to forget.
    corr_thread = corr_result = None
    stop_evt_corr = threading.Event()
    if corr_cli is not None:
        corr_result = {}
        corr_path = os.path.join(a.out, "corrections.jsonl")
        corr_thread = threading.Thread(
            target=corrections.record_corrections,
            args=(a.ntrip, corr_path, a.duration + a.lead),
            kwargs={"gga_source": corr_src, "stop_evt": stop_evt_corr,
                    "result": corr_result, "client": corr_cli},
            daemon=True)
        corr_thread.start()

    # ── sidecar, written NOW rather than only at the end ──────────────────
    # A drive is one-shot. If the process dies mid-capture -- and it can, UHD
    # throws usb_error from its transport thread, which ABORTS the process with
    # no traceback -- the old code left two multi-GB files with no metadata at
    # all: no serials, no frequencies, no rates, and crucially no utc_rf_start,
    # so nothing could ever be aligned to them again. Everything below is
    # already known at the arm instant, so commit it before streaming starts
    # and mark it "streaming"; the final write replaces that with the outcome.
    meta_early = {
        "status": "streaming",
        "utc_arm": utc_arm.isoformat(), "t0_device_s": t0, "mcr": a.mcr,
        "fmt": a.fmt, "serials": serials, "antenna": a.ant,
        # not knowable yet: it comes from the first samples' timestamps
        "measured_offset_ns": None, "autogain": a.autogain,
        "lead_s": a.lead, "duration_s": a.duration,
        # host UTC of the FIRST RF SAMPLE. This is the anchor every other log
        # aligns to, so it is the single most important field to not lose.
        "utc_rf_start": (utc_arm
                         + timedelta(seconds=t0 - dev_t_at_arm)).isoformat(),
        "nframes": NFRAMES,
        "legs": [{"leg": LEG[ch], "file": os.path.basename(
                      os.path.join(a.out, f"{LEG[ch]}_{freqs[ch]/1e6:.1f}MHz_"
                                          f"{rates[ch]/1e6:.0f}Msps.{a.fmt}")),
                  "freq_hz": freqs[ch], "rate_sps": rates[ch],
                  "gain_db": gains[ch]} for ch in range(2)],
    }
    with open(os.path.join(a.out, "run.json"), "w") as f:
        json.dump(meta_early, f, indent=2)
    print(f"[out] sidecar pre-written (status=streaming) — a crash mid-capture "
          f"now leaves usable metadata")

    # Collector pauses can't come from the sample buffers (numpy arrays aren't
    # GC-tracked, and the pool never allocates mid-capture anyway), but ordinary
    # Python-object churn (status-line formatting etc.) can still trigger the
    # cyclic GC. Cheap belt-and-braces: suspend it for the capture window.
    gc.disable()
    stop_evt = threading.Event()
    result = {}
    rx_threads, writer_threads, files = [], [], []
    n_total = int(rates[0] * a.duration)      # same for both: rates are equal
    interrupted = False
    for ch in range(2):
        fname = os.path.join(a.out, f"{LEG[ch]}_{freqs[ch]/1e6:.1f}MHz_{rates[ch]/1e6:.0f}Msps.{a.fmt}")
        files.append(fname)
        # Pre-allocate the leg's entire buffer budget up front: queue_depth
        # in-flight chunks (+2 slack: one in the receiver's hands, one in the
        # writer's). Memory = (depth+2) x CHUNK x bytes/sample per leg --
        # default 64 -> ~264 MiB/leg at sc16 (~132 MiB at sc8), ~528 MiB total
        # for both legs. Deterministic: nothing is allocated during capture.
        q = queue.Queue()                     # unbounded; the pool is the bound
        pool = queue.Queue()
        for _ in range(a.queue_depth + 2):
            pool.put(np.empty((1, CHUNK), dtype=np_dtype))
        rt = threading.Thread(target=rx_receiver,
                              args=(streamers[ch], q, pool, n_total,
                                    LEG[ch], rates[ch], stop_evt, result,
                                    a.lead + 5.0),
                              daemon=True)
        wt = threading.Thread(target=rx_writer,
                              args=(fname, q, pool, view_dtype, np_dtype, LEG[ch],
                                    result, stop_evt),
                              daemon=True)
        rx_threads.append(rt)
        writer_threads.append(wt)
        rt.start()
        wt.start()

    try:
        t_end = time.time() + a.lead + a.duration + 5
        while any(th.is_alive() for th in rx_threads) and time.time() < t_end:
            time.sleep(2)
            el = max(usrps[0].get_time_now(0).get_real_secs() - t0, 0)
            print(f"\r[rec] t+{el:7.1f}s  L1 ovf={result.get('L1_overflows',0)} "
                  f"L2 ovf={result.get('L2_overflows',0)}   ", end="", flush=True)
    except KeyboardInterrupt:
        print("\n[rec] interrupted — stopping")
        interrupted = True
    stop_evt.set()
    stop = uhd.types.StreamCMD(uhd.types.StreamMode.stop_cont)
    for rx in streamers:
        rx.issue_stream_cmd(stop)
    for th in rx_threads:
        th.join(timeout=10)
    for th in writer_threads:
        th.join(timeout=30)   # may still be draining a backlog after receivers stop
    undrained = [LEG[ch] for ch in range(2) if writer_threads[ch].is_alive()]
    if corr_thread is not None:
        stop_evt_corr.set()
        corr_thread.join(timeout=15)
        if corr_src is not None:
            corr_src.close()
    gc.enable()

    # first-sample alignment check — the whole point of this tool
    ts = [result.get("L1_first_ts"), result.get("L2_first_ts")]
    print(f"\n[chk] first-sample device time: L1 = {ts[0]}  L2 = {ts[1]}")
    offset_ns = None
    if None in ts:
        print("[chk] WARNING: missing timestamp on one leg — treat capture as suspect.")
    else:
        offset_ns = (ts[0] - ts[1]) * 1e9
        metres = abs(offset_ns) * 0.2998
        if abs(offset_ns) <= MAX_LEG_OFFSET_NS:
            print(f"[chk] PASS — legs offset by {offset_ns:.1f} ns "
                  f"({metres:.2f} m), i.e. the same sample instant.")
        else:
            print(f"[chk] FAIL — legs differ by {offset_ns:.1f} ns = "
                  f"{metres:.1f} m of inter-band range bias.")
            print("[chk]   Usable only if that is corrected out in "
                  "post-processing. It is recorded as")
            print("[chk]   'measured_offset_ns' in run.json.")

    status = capture_status(result, n_total, interrupted, undrained, offset_ns)
    meta = dict(meta_early)
    meta.update({
        "status": status,
        "writer_errors": {l: result.get(f"{l}_writer_error") for l in LEG
                          if result.get(f"{l}_writer_error")} or None,
        "measured_offset_ns": offset_ns,
        "corrections": corr_result,   # None unless --ntrip was used
        "legs": [{"leg": LEG[ch], "file": os.path.basename(files[ch]),
                  "freq_hz": freqs[ch], "rate_sps": rates[ch], "gain_db": gains[ch],
                  "samples": result.get(f"{LEG[ch]}_samples"),
                  "overflows": result.get(f"{LEG[ch]}_overflows"),
                  "gaps": result.get(f"{LEG[ch]}_gaps", []),
                  "gap_samples": sum(g["n_samples"]
                                     for g in result.get(f"{LEG[ch]}_gaps", [])),
                  "first_ts": result.get(f"{LEG[ch]}_first_ts"),
                  "max_off_cpu_ms": (result.get(f"{LEG[ch]}_max_off_cpu", 0.0)
                                     * 1e3) or None,
                  } for ch in range(2)],
    })
    mpath = os.path.join(a.out, "run.json")
    with open(mpath, "w") as f:
        json.dump(meta, f, indent=2)
    for ch in range(2):
        g = result.get(f"{LEG[ch]}_gaps", [])
        gs = sum(x["n_samples"] for x in g)
        extra = (f", {len(g)} gap(s) zero-filled = {gs:,} samples "
                 f"({gs/rates[ch]*1e3:.2f} ms)") if g else ""
        print(f"[out] {files[ch]}  ({result.get(f'{LEG[ch]}_samples',0):,} samples, "
              f"{result.get(f'{LEG[ch]}_overflows',0)} overflows{extra})")
    print(f"[out] sidecar: {mpath}")
    if any(result.get(f"{l}_gaps", []) for l in LEG):
        print("[out] NOTE: dropped samples were ZERO-FILLED, so the time base is intact "
              "and later samples are still in the right place. The filled spans are "
              "dead air — mask them in post-processing (positions are in run.json).")
    if any(result.get(f"{l}_overflows", 0) for l in LEG):
        print("[out] WARNING: overflows occurred — check USB controllers / NVMe sustained write.")
    if status != "complete":
        short = ", ".join(f"{l} {result.get(f'{l}_samples', 0)/rates[0]:.1f} s"
                          for l in LEG)
        print(f"[out] CAPTURE {status.upper()}: asked for {a.duration:g} s, got {short}.")
        if undrained:
            print(f"[out]   {' and '.join(undrained)}: the disk was still behind "
                  f"after 30 s, so the end of the file is missing.")
        sys.exit(1)


def main():
    # Before the radios open, so UHD's own threads can inherit it if they do.
    qos = raise_qos()
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--serials", required=True, help="serialL1,serialL2")
    common.add_argument("--mcr", type=float, default=56e6,
                   help="master clock rate, shared by both units (default 56e6)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe", parents=[common], help="check external ref + PPS on both units")

    r = sub.add_parser("record", parents=[common], help="PPS-coherent dual-band capture")
    r.add_argument("--freqs", default="1584.5e6,1223e6",
                   help="centers, Hz (L1,L2; default 1584.5e6,1223e6)")
    r.add_argument("--rates", default="56e6,56e6",
                   help="sample rates, sps (L1,L2; must be equal; default 56e6,56e6)")
    r.add_argument("--gains", default="40,40",
                   help="ignored per-leg if --autogain is set")
    r.add_argument("--autogain", action="store_true",
                   help="find each leg's gain automatically before recording: ramp up "
                        "from 0 dB until ADC RMS clears a healthy target (or back off "
                        "if peak nears clipping), then fix that gain for the capture. "
                        "Overrides --gains.")
    r.add_argument("--ant", default="RX2", choices=["RX2", "TX/RX"])
    r.add_argument("--fmt", default="sc16", choices=list(FMTS))
    r.add_argument("--duration", type=float, required=True, help="seconds")
    r.add_argument("--lead", type=float, default=2.0, help="arm lead time, s")
    r.add_argument("--out", required=True, help="output directory")
    r.add_argument("--ntrip", help="also capture GNSS corrections in this same run: "
                                   "host:port:MOUNT:USER:PASS (RTCM3 or SPARTN; format "
                                   "is auto-detected). Written "
                                   "to corrections.jsonl beside the IQ.")
    r.add_argument("--gga", help="GGA source pushed to the caster. "
                                 "'serial:PORT[:BAUD]' = live position from an NMEA "
                                 "receiver (USE THIS ON A DRIVE), 'octoclock[:ADDR]' = "
                                 "the OctoClock-G's GPSDO, or 'LAT,LON[,ALT]' for a "
                                 "fixed point (bench only). South of the equator write "
                                 "'static:-33.9,151.2' so the minus sign is not "
                                 "read as an option.")
    r.add_argument("--gga-timeout", type=float, default=30.0, dest="gga_timeout",
                   help="seconds to wait for the first sentence from a LIVE "
                        "--gga source before refusing to start (default 30)")
    r.add_argument("--allow-no-gga", action="store_true", dest="allow_no_gga",
                   help="start even if a live --gga source never produces a "
                        "sentence (the corrections log will likely be empty)")
    r.add_argument("--queue-depth", type=int, default=64, dest="queue_depth",
                   help="in-flight chunk budget between rx_receiver and rx_writer per leg "
                        "(default 64, ~1.2 s of slack at 56 Msps). Buffers are all "
                        "pre-allocated: RAM = (depth+2) x 4 MiB per leg at sc16 "
                        "(~264 MiB/leg default). Raise to absorb longer write stalls.")

    a = p.parse_args()
    # Logged so a run's QoS is on record next to its overflow count.
    print("[qos ] streaming threads at user-interactive QoS" if qos else
          "[qos ] default QoS (B200_DEFAULT_QOS set, or not macOS)")
    {"probe": cmd_probe, "record": cmd_record}[a.cmd](a)


if __name__ == "__main__":
    main()
