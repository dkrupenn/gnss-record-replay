#!/usr/bin/env python3
"""
replay_corrections.py — feed a recorded correction stream back to the receiver,
time-aligned to the RF replay, and measure how well the receiver does.

The RF replay (b200_replay.py) puts the recorded sky back into the receiver.
This puts the recorded corrections back beside it, at the offsets they
originally arrived at. A receiver rejects corrections whose age exceeds its
limit, so the alignment matters to within a second or two.

run_cmfix.sh runs the whole sequence. By hand, start THIS first: it cold-starts
the receiver, which takes about 35 s, and then waits for the stamp file.

  1. python3 replay_corrections.py --load <capture> --port <serial port> \\
         --configure --cold-start --stamp /tmp/rf_start.json
  2. once it says "waiting for /tmp/rf_start.json", in a second terminal:
     python3 b200_replay.py --serials AAAA,BBBB --load <capture> \\
         --gains 89.75,89.75 --stamp /tmp/rf_start.json

It reports time to FLOAT, time to FIXED, and how much of the time after the
first fix the receiver held FIXED. With --no-corrections, for a capture that
has none, it measures what the receiver does on the RF alone.

LOOPING
-------
--soak and --repeat restart the capture from its beginning. Every wrap is a
jump back in position and in GPS time, so the receiver has to re-acquire.
Playing the samples backwards does not turn it into a return journey: the
spreading codes would run backwards too, and no receiver could acquire them.
To test an out-and-back route, record one.

Exit status: 0 when the measurement ran, 2 when the receiver stopped
responding, 1 on any other failure.

Requires: pip install pyubx2 pyserial (and hid, for the attenuator).
"""

import argparse
import base64
import errno
import ipaddress
import json
import os
import socket
import statistics
import sys
import threading
import time
from datetime import datetime

try:
    import serial
except ImportError:
    sys.exit("pyserial required:  pip install pyserial")

import rudat
# The position statistics live in compare_runs.py so the per-run summary and
# the cross-run comparison cannot disagree about what a segment is.
import compare_runs
from receivers import CARR, FIX
from stop_signals import raise_on_stop
from nmea_receiver import NmeaReceiver
from ublox_receiver import UbloxReceiver, nav_pvt, nav_sig

RECEIVERS = {"ublox": UbloxReceiver, "nmea": NmeaReceiver}

# Time to FIXED ranged 60-355 s on the reference rig, so a shorter run cannot
# tell "never fixes" from "had not fixed yet".
CONCLUSIVE_S = 400.0

# A fix lost this soon after a loop wrap was lost to the wrap.
WRAP_LOSS_S = 10.0

# Two settings closer than this are not told apart, however steady each was:
# one epoch in a default --ab dwell at 1 Hz is already 5 points.
AB_FLOOR = 5.0

# Position columns are appended, not interleaved, so anything that reads the
# first six by position (overlays, older notebooks) keeps working.
CSV_HEADER = ("t_s,fixType,carrSoln,numSV,band1,band2,"
              "lat_deg,lon_deg,height_m,hAcc_m,vAcc_m,"
              "itow_ms,diffSoln,corrAge,sigSpartn,sigTotal,corUsed,"
              "timeOK,lost1,lost2")

# A band-2 peak this size cannot be noise or a single stray epoch, so a run
# that reached it had a working L2 path whatever the mean says afterwards.
BAND2_WAS_REAL = 4


def n_or_dash(v, spec):
    """format(v, spec) for an integer, or a dash as wide when v is unknown."""
    if v is not None:
        return format(v, spec)
    width = int(spec.strip("<>d") or 0)
    return "-".ljust(width) if spec.startswith("<") else "-".rjust(width)


def band2_story(n2_run, n2_peak):
    """Which band-2 fault a run has, if any: present | collapsed | absent.

    The run mean alone cannot tell these apart, and they have different causes:
    a run that tracked 14 band-2 satellites at t=26 s and none after t=80 s
    averages 0.5, the same as one that never tracked any.
    """
    if n2_run >= 1.0:
        return "present"
    return "collapsed" if n2_peak >= BAND2_WAS_REAL else "absent"


def load_log(path):
    """Return (header, [(t_rel, bytes), ...]) from a corrections.jsonl."""
    header, recs = None, []
    with open(path) as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                print(f"[log ] skipping unparseable line {ln}")
                continue
            if "_header" in rec:
                header = rec
                continue
            if "t" in rec and "d" in rec:
                try:
                    recs.append((float(rec["t"]), base64.b64decode(rec["d"])))
                except Exception:
                    print(f"[log ] skipping bad payload on line {ln}")
    if header is None:
        print("[log ] WARNING: no header line — format unknown, cannot enable "
              "the right input protocol")
    recs.sort(key=lambda r: r[0])
    return header, recs


def resolve_offset(meta, header):
    """(seconds to add to each record's t to place it relative to the first RF
    sample, error). Positive: the corrections started after the RF."""
    rf = meta.get("utc_rf_start")
    started = (meta.get("corrections") or {}).get("started_utc") \
        or (header or {}).get("started_utc")
    if not rf or not started:
        return None, ("run.json lacks utc_rf_start or corrections.started_utc, "
                      "so the corrections cannot be aligned to the RF")
    dt = datetime.fromisoformat(started) - datetime.fromisoformat(rf)
    return dt.total_seconds(), None


def make_events(recs, offset, pass_s):
    """[(seconds after the first RF sample, bytes)] for one pass, in order.

    One empty tick per second is mixed in. The loop checks the time limits and
    the receiver's health on every event, so without ticks a gap in the
    correction stream would delay those checks, and a capture with no
    corrections at all could not be measured. Records from after the RF ends
    are dropped: when looping they would land in the next pass.
    """
    ev = [(offset + t, d) for t, d in recs if offset + t < pass_s]
    ev += [(float(i), b"") for i in range(int(pass_s) + 1)]
    ev.sort(key=lambda e: e[0])
    return ev


def ab_scheduler(settings, dwell, settle, cycles, warmup, mon, stop_evt,
                 windows):
    """Interleaved A/B crossover: alternate the attenuation inside ONE session.

    Cold-started runs pay time-to-FIXED every time, and none of that measures
    the level. This waits once for the fix, then alternates the attenuation and
    scores each dwell separately. Convergence state, satellite geometry and
    host load are shared between the settings instead of differing.

    What it cannot say is how well a COLD receiver converges at each level.
    """
    t0 = time.time()
    while mon.snapshot()["first_fixed"] is None:
        if stop_evt.is_set():
            return
        if time.time() - t0 > warmup:
            print(f"[ab  ] never fixed within {warmup:.0f}s — stopping, there "
                  f"is nothing to compare")
            stop_evt.set()
            return
        time.sleep(0.5)
    print(f"[ab  ] fixed after {time.time()-t0:.0f}s — starting the schedule")
    for c in range(cycles):
        for db in settings:
            if stop_evt.is_set():
                return
            try:
                rudat.set_level(db)
            except rudat.RudatError as exc:
                # Scoring this dwell would credit the setting before it.
                print(f"[ab  ] could not set {db:g} dB, stopping: {exc}")
                stop_evt.set()
                return
            t_start = time.time()
            # The settle time is excluded, or each setting would be charged
            # for the previous one's transition.
            windows.append({"db": db, "cycle": c + 1,
                            "t1": t_start + dwell,
                            "score_from": t_start + settle})
            print(f"[ab  ] cycle {c+1}/{cycles}  {db:g} dB  "
                  f"({dwell:.0f}s, scoring after {settle:.0f}s)")
            if stop_evt.wait(dwell):
                return
    print("[ab  ] schedule complete")
    stop_evt.set()


def score_ab_windows(windows, samples, t_run):
    """FIXED fraction per A/B dwell, and the per-setting summary.

    `windows` are absolute wall-clock dwells from ab_scheduler; `samples` are
    the Monitor's (elapsed_since_t_run, carrSoln) pairs. The settle portion of
    each dwell is excluded, so a setting is never charged for the previous
    one's transition. Pure function: no serial port, no attenuator.
    """
    per_dwell, per_setting = [], {}
    for w in windows:
        lo = w["score_from"] - t_run
        hi = w["t1"] - t_run
        vals = [c for t, c in samples if lo <= t < hi]
        if not vals:
            per_dwell.append({"db": w["db"], "cycle": w["cycle"],
                              "epochs": 0, "fixed": None})
            continue
        f = sum(1 for v in vals if v == 2) / len(vals)
        per_dwell.append({"db": w["db"], "cycle": w["cycle"],
                          "epochs": len(vals), "fixed": f})
        per_setting.setdefault(w["db"], []).append(f)

    summary = []
    for db in sorted(per_setting):
        fs = per_setting[db]
        summary.append({
            "db": db, "dwells": len(fs),
            "mean": sum(fs) / len(fs) * 100.0,
            "spread": (max(fs) - min(fs)) * 100.0 if len(fs) > 1 else 0.0,
        })

    verdict = None
    if len(summary) >= 2:
        ranked = sorted(summary, key=lambda r: -r["mean"])
        best, second = ranked[0], ranked[1]
        gap = best["mean"] - second["mean"]
        # The within-setting dwell spread IS the noise estimate for this run.
        # A gap smaller than it is scatter, not a difference. One dwell per
        # setting measures no scatter at all.
        noise = max([AB_FLOOR] + [r["spread"] for r in summary])
        repeated = min(r["dwells"] for r in summary) >= 2
        verdict = {"best": best["db"], "second": second["db"], "gap": gap,
                   "noise": noise, "repeated": repeated,
                   "decisive": repeated and gap > noise}
    return {"dwells": per_dwell, "summary": summary, "verdict": verdict}


def report_level():
    """Print the attenuator's setting, and warn if nothing can get through."""
    try:
        db = rudat.get_level()
    except rudat.RudatError as exc:
        print(f"[atten] could not read the attenuator: "
              f"{str(exc).splitlines()[0]}")
        print("[atten] check it by hand before trusting this run")
        return
    print(f"[atten] attenuator at {db:g} dB")
    if db >= 85:
        print("[atten] WARNING: that is close to full attenuation. Units "
              "without power-up memory")
        print("[atten]          return to maximum on every power cycle")


class Monitor(threading.Thread):
    """Read the receiver and track how the fix develops."""

    def __init__(self, rx, stop_evt):
        super().__init__(daemon=True)
        self.rx, self.stop_evt = rx, stop_evt
        caps = UbloxReceiver if rx is None else rx
        self.carrier_lock = caps.carrier_lock
        self.corrections = caps.corrections
        # None, not 0, for what this receiver does not report.
        lk = 0 if self.carrier_lock else None
        co = 0 if self.corrections else None
        self.t0 = time.time()
        self.fix = self.numSV = self.carr = None
        self.cor_msgs = co
        self.cor_used = co
        self.cor_notused = co
        self.cor_err = co
        self.cor_encrypted = co
        self.cor_decrypted = co
        self.cor_protocols = {}
        self.cor_types = {}
        self.b1 = self.b2 = lk         # sats with carrier lock, per band
        self.b1_any = self.b2_any = lk  # sats with any usable signal, per band
        self.sig_spartn = co            # signals with corrections applied
        self.sig_total = 0
        self.sigids = {}                # (gnssId,sigId) -> carrier-locked count
        self.b1_cno = self.b2_cno = 0.0
        # Per-epoch medians accumulated over the RUN. The last epoch's value
        # depends on where on the route the run ended, so it can make two runs
        # at the same level look 4 dB apart.
        self.b1_hist = []
        self.b2_hist = []
        self.n1_hist = []          # carrier-locked count per epoch, band 1
        self.n2_hist = []
        self.sp_hist = []          # fraction of signals with SPARTN applied
        self.first_float = None
        self.first_fixed = None
        self.first_3d = None
        self.first_band2 = None
        # (t, fix, carr, numSV, b1, b2, lat, lon, height_m, hAcc_m, vAcc_m,
        #  itow, diffSoln, corrAge, sigSpartn, sigTotal, corUsed,
        #  timeOK, lost1, lost2) -- see CSV_HEADER
        self.series = []
        self.b1_set, self.b2_set = set(), set()
        self.lost1_acc = self.lost2_acc = lk
        self.last_msg = time.time()     # any parsed message, for liveness
        self.carr_samples = []          # (t, carrSoln) for duty accounting
        self.lock = threading.Lock()

    def _nav_sig(self, msg):
        """One UBX NAV-SIG."""
        self._signals(nav_sig(msg))

    def _nav_pvt(self, msg):
        """One UBX NAV-PVT."""
        self._epoch(nav_pvt(msg))

    def _signals(self, sigs):
        """One set of signals: per-band carrier locks, C/N0 and lock losses."""
        b1, b2, b1a, b2a = set(), set(), set(), set()
        spartn = tot = 0
        ids = {}
        c1, c2 = [], []
        for s in sigs:
            if (s.cno or 0) < 20:
                continue
            tot += 1
            if s.corrected:
                spartn += 1
            second = s.band == 2
            (c2 if second else c1).append(s.cno)
            (b2a if second else b1a).add((s.gnss, s.sv))
            if s.locked:
                (b2 if second else b1).add((s.gnss, s.sv))
                ids[(s.gnss, s.sig)] = ids.get((s.gnss, s.sig), 0) + 1
        with self.lock:
            if self.carrier_lock:
                # Signals carrier-locked last NAV-SIG epoch and not now. A
                # FIXED drop that coincides with a burst of these is an RF
                # or reference transient; one where every lock holds is on
                # the correction or solution side. Accumulated until the
                # next NAV-PVT row, since NAV-SIG only comes every 5 s.
                self.lost1_acc += len(self.b1_set - b1)
                self.lost2_acc += len(self.b2_set - b2)
                self.b1_set, self.b2_set = b1, b2
                self.b1, self.b2 = len(b1), len(b2)
                self.n1_hist.append(len(b1))
                self.n2_hist.append(len(b2))
            self.b1_any, self.b2_any = len(b1a), len(b2a)
            if c1:
                self.b1_cno = statistics.median(c1)
                self.b1_hist.append(self.b1_cno)
            if c2:
                self.b2_cno = statistics.median(c2)
                self.b2_hist.append(self.b2_cno)
            if self.corrections:
                self.sig_spartn = spartn
                if tot:
                    self.sp_hist.append(spartn / tot)
            self.sig_total = tot
            self.sigids = ids

    def _epoch(self, ep):
        """One navigation epoch: update state, then append one series row."""
        with self.lock:
            if ep.fix is not None:
                self.fix = ep.fix
            if ep.num_sv is not None:
                self.numSV = ep.num_sv
            el = time.time() - self.t0
            # 5 is a time-only fix, without a position.
            if ep.fix in (3, 4) and ep.fix_ok != 0 \
                    and self.first_3d is None:
                self.first_3d = el
            if self.b2 and self.first_band2 is None:
                self.first_band2 = el
            # carrSoln is taken from THIS message before the row is written,
            # so a row never pairs a FLOAT position with a FIXED label.
            c = ep.carr
            if c is not None:
                self.carr = c
                self.carr_samples.append((el, c))
                if c >= 1 and self.first_float is None:
                    self.first_float = el
                if c == 2 and self.first_fixed is None:
                    self.first_fixed = el
            # One row per navigation epoch. Without this a 480 s run and an
            # 81 s run can only be compared by their end states, which is
            # meaningless while the receiver is still converging -- L2C
            # acquisition is L1-aided and lags by minutes, so an early
            # snapshot always looks like failure.
            self.series.append((round(el, 1), self.fix, self.carr,
                                self.numSV, self.b1, self.b2)
                               + tuple(ep.position)
                               + (ep.itow, ep.diff_soln, ep.corr_age)
                               + (self.sig_spartn, self.sig_total,
                                  self.cor_used, ep.time_ok,
                                  self.lost1_acc, self.lost2_acc))
            if self.carrier_lock:
                self.lost1_acc = self.lost2_acc = 0

    def _correction(self, cor):
        """One correction message the receiver reports having ingested."""
        with self.lock:
            self.cor_msgs += 1
            if cor.used is True:
                self.cor_used += 1
            elif cor.used is False:
                self.cor_notused += 1
            if cor.error:
                self.cor_err += 1
            if cor.encrypted:
                self.cor_encrypted += 1
            if cor.decrypted:
                self.cor_decrypted += 1
            pr = cor.protocol
            self.cor_protocols[pr] = self.cor_protocols.get(pr, 0) + 1
            mt = cor.msg_type
            if mt is not None:
                self.cor_types[mt] = self.cor_types.get(mt, 0) + 1

    def run(self):
        for kind, rec in self.rx.read(self.stop_evt):
            with self.lock:
                self.last_msg = time.time()
            if kind == "signals":
                self._signals(rec)
            elif kind == "epoch":
                self._epoch(rec)
            elif kind == "correction":
                self._correction(rec)

    def snapshot(self):
        with self.lock:
            return dict(fix=self.fix, numSV=self.numSV, carr=self.carr,
                        cor_msgs=self.cor_msgs, cor_used=self.cor_used,
                        cor_notused=self.cor_notused, cor_err=self.cor_err,
                        cor_encrypted=self.cor_encrypted,
                        cor_decrypted=self.cor_decrypted,
                        b1=self.b1, b2=self.b2,
                        b1_any=self.b1_any, b2_any=self.b2_any,
                        b1_cno=self.b1_cno, b2_cno=self.b2_cno,
                        b1_run=(statistics.mean(self.b1_hist)
                                if self.b1_hist else 0.0),
                        b2_run=(statistics.mean(self.b2_hist)
                                if self.b2_hist else 0.0),
                        b1_n=len(self.b1_hist),
                        n1_run=(statistics.mean(self.n1_hist)
                                if self.n1_hist else 0.0),
                        n2_run=(statistics.mean(self.n2_hist)
                                if self.n2_hist else 0.0),
                        # The run mean cannot tell "band 2 never appeared" from
                        # "band 2 was tracked and then collapsed".
                        n2_peak=max(self.n2_hist) if self.n2_hist else 0,
                        n2_peak_frac=((self.n2_hist.index(max(self.n2_hist))
                                       / len(self.n2_hist))
                                      if self.n2_hist else 0.0),
                        sp_run=(statistics.mean(self.sp_hist)
                                if self.sp_hist else 0.0),
                        sig_spartn=self.sig_spartn, sig_total=self.sig_total,
                        sigids=dict(self.sigids),
                        silent_for=time.time() - self.last_msg,
                        cor_protocols=dict(self.cor_protocols),
                        cor_types=dict(self.cor_types),
                        first_float=self.first_float,
                        first_fixed=self.first_fixed,
                        first_3d=self.first_3d, first_band2=self.first_band2,
                        n_carr=len(self.carr_samples))

    def duty(self):
        """Fraction of carrSoln samples in FLOAT+ and in FIXED, whole run."""
        with self.lock:
            if not self.carr_samples:
                return 0.0, 0.0
            vals = [c for _, c in self.carr_samples]
            n = len(vals)
            return (sum(1 for v in vals if v >= 1) / n,
                    sum(1 for v in vals if v == 2) / n)

    def lap_stats(self, t0, t1):
        """FIXED duty and re-acquisition time inside one lap of a loop.

        t0 and t1 are seconds since self.t0, as in carr_samples. "ttf" counts
        from t0 to the first FIXED after the fix was lost: the first epochs
        after a wrap still carry the old one. "lost" is False when the wrap did
        not cost the fix. Whole-run duty
        hides what a soak test exists to find: a receiver that degrades lap
        after lap. Per-lap numbers show it, and separate it from the
        re-acquisition each loop wrap costs -- which is an artefact of the
        replay restarting, not a fault in the receiver.
        """
        with self.lock:
            vals = [(t, c) for t, c in self.carr_samples if t0 <= t < t1]
        if not vals:
            return None
        fixed = sum(1 for _, c in vals if c == 2)
        gone = next((t for t, c in vals if c != 2 and t < t0 + WRAP_LOSS_S),
                    None)
        ttf = None if gone is None else next(
            (t - t0 for t, c in vals if c == 2 and t > gone), None)
        return {"epochs": len(vals), "fixed": fixed / len(vals),
                "lost": gone is not None, "ttf": ttf}

    def duty_after_fix(self):
        """FIXED fraction counted only AFTER the first fix.

        Whole-run duty conflates two independent things: how long acquisition
        took, and how well the fix HOLDS once achieved. Time-to-FIXED varied
        65-355 s across runs at an identical level, so a run that fixed late
        scores badly on hold quality even if it then held perfectly. This
        metric isolates hold quality, which is what a firmware A/B comparison
        actually wants.
        """
        with self.lock:
            if self.first_fixed is None or not self.carr_samples:
                return None, 0
            after = [c for t, c in self.carr_samples if t >= self.first_fixed]
            if not after:
                return None, 0
            return sum(1 for v in after if v == 2) / len(after), len(after)


def local_addresses():
    """IPv4 addresses another device could reach this computer on."""
    out = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            a = info[4][0]
            if not is_loopback(a) and a not in out:
                out.append(a)
    except socket.gaierror:
        pass
    return out


def is_loopback(host):
    """True when nothing off this machine can reach that bind address.

    Resolves the name rather than matching its text: "localhost" is loopback
    too, and it is the spelling someone is most likely to type.
    """
    if host in ("localhost", "::1"):
        return True
    try:
        addrs = {i[4][0] for i in socket.getaddrinfo(host, None)}
    except socket.gaierror:
        return False
    if not addrs:
        return False
    try:
        return all(ipaddress.ip_address(a).is_loopback for a in addrs)
    except ValueError:
        return False


def parse_serve(spec):
    """Split --serve into (host, port). Loopback unless an address is given.

    The caster serves the stream to whoever asks, so exposing it to a network
    should be an explicit act: give the address of the one interface the device
    under test is on.
    """
    host, _, port = str(spec).rpartition(":")
    if not port.isdigit() or not 0 < int(port) < 65536:
        sys.exit(f"--serve needs [ADDR:]PORT, got {spec!r}")
    return (host or "127.0.0.1"), int(port)


class Caster(threading.Thread):
    """A minimal NTRIP caster that re-serves the recorded corrections.

    Why this exists: a device with its own NTRIP client should be tested
    through that client. Point its caster address here and it keeps its real
    socket handling and reconnect behaviour; only the address changes.

    Records go out on the same schedule as to the serial receiver, not as fast
    as the socket accepts them: a whole log delivered in one second would be
    rejected as stale.

    Any mountpoint name and any credentials are accepted. This is a tool for a
    bench network.
    """

    def __init__(self, host, port, mount, fmt, timeout=0.5):
        super().__init__(daemon=True)
        self.host = host
        self.port, self.mount, self.timeout = port, mount or "REPLAY", timeout
        self.fmt = {"RTCM3": "RTCM 3"}.get(fmt, fmt)
        self.clients, self.lock = [], threading.Lock()
        self.stopping, self.srv = False, None
        self.served_b = self.peak = 0

    def _drain(self, c):
        """Discard whatever the client sent (NTRIP clients push NMEA GGA).

        Never reading it fills the socket receive buffer, the client then
        blocks on its own write, and a caster that ignores GGA ends up
        stalling the very client it is feeding.
        """
        c.setblocking(False)
        try:
            while True:
                if not c.recv(4096):
                    return False
        except (BlockingIOError, InterruptedError):
            return True
        except OSError:
            return False
        finally:
            c.setblocking(True)
            c.settimeout(self.timeout)

    def _handshake(self, conn):
        conn.settimeout(5.0)
        req = b""
        while b"\r\n\r\n" not in req and len(req) < 4096:
            chunk = conn.recv(1024)
            if not chunk:
                return None
            req += chunk
        head = req.decode("latin-1", "replace")
        parts = head.split("\r\n", 1)[0].split()
        path = parts[1] if len(parts) > 1 else "/"
        if path in ("/", ""):
            body = (f"STR;{self.mount};{self.mount};{self.fmt};;;;;;;0.00;0.00;"
                    f"0;0;replay;none;N;N;0;\r\nENDSOURCETABLE\r\n")
            conn.sendall(("SOURCETABLE 200 OK\r\nContent-Type: text/plain\r\n"
                          f"Content-Length: {len(body)}\r\n\r\n"
                          + body).encode())
            return None
        if "ntrip-version: ntrip/2.0" in head.lower():
            conn.sendall(b"HTTP/1.1 200 OK\r\nNtrip-Version: Ntrip/2.0\r\n"
                         b"Content-Type: gnss/data\r\nCache-Control: no-store\r\n"
                         b"Connection: close\r\n\r\n")
        else:
            conn.sendall(b"ICY 200 OK\r\n\r\n")
        return path.lstrip("/") or self.mount

    def listen(self):
        """Open the port, or exit: a run that serves nobody measures nothing
        about the device it was meant to feed."""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind((self.host, self.port))
            srv.listen(8)
        except OSError as e:
            srv.close()
            msg = f"[cast] cannot listen on {self.host}:{self.port}: {e}"
            if e.errno == errno.EADDRNOTAVAIL and local_addresses():
                msg += ("\n[cast] this computer's addresses are: "
                        + ", ".join(local_addresses()))
            sys.exit(msg)
        srv.settimeout(0.5)
        self.srv = srv
        print(f"[cast] NTRIP caster on {self.host}:{self.port}, "
              f"mount /{self.mount}")
        if is_loopback(self.host):
            print(f"[cast] WARNING: {self.host} is loopback, so only programs "
                  f"on this computer can")
            print(f"[cast]          connect. For another device use --serve "
                  f"<this computer's address>:{self.port}")
        elif self.host == "0.0.0.0":
            print("[cast] WARNING: open on every network interface, without a "
                  "password")

    def run(self):
        while not self.stopping:
            try:
                conn, addr = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            # Its own thread, so a client that connects and says nothing
            # cannot keep the others from subscribing.
            threading.Thread(target=self._serve, daemon=True,
                             args=(conn, f"{addr[0]}:{addr[1]}")).start()

    def _serve(self, conn, who):
        """Handshake with one client, then hand it to broadcast()."""
        try:
            mount = self._handshake(conn)
        except OSError:
            mount = None
        if mount is None:
            conn.close()
            return
        conn.settimeout(self.timeout)
        with self.lock:
            if self.stopping:
                conn.close()
                return
            self.clients.append([conn, who])
            n = len(self.clients)
            self.peak = max(self.peak, n)
        print(f"[cast] {who} subscribed to /{mount} ({n} client(s))")

    def broadcast(self, data):
        """Send one record to every client. Never block the scheduler.

        A slow or wedged client is dropped rather than allowed to stall the
        loop -- the timing of the corrections is the measurement, and one bad
        socket must not be able to corrupt it.
        """
        with self.lock:
            clients = list(self.clients)
        dead = []
        for item in clients:
            conn, who = item
            try:
                if not self._drain(conn):
                    raise OSError("peer closed")
                conn.sendall(data)
                self.served_b += len(data)
            except OSError as e:
                dead.append((item, e))
        for item, e in dead:
            with self.lock:
                if item in self.clients:
                    self.clients.remove(item)
            try:
                item[0].close()
            except OSError:
                pass
            print(f"[cast] dropped {item[1]}: {e}")

    def stop(self):
        with self.lock:
            self.stopping = True
            socks = [c for c, _ in self.clients]
        if self.srv:
            socks.append(self.srv)
        for sock in socks:
            try:
                sock.close()
            except OSError:
                pass


def parse_args():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--load", required=True,
                   help="capture directory holding run.json and corrections.jsonl")
    p.add_argument("--port", required=True, help="the receiver's serial port")
    p.add_argument("--baud", type=int, default=460800,
                   help="matters for a UART only; USB ignores it")
    p.add_argument("--receiver", choices=sorted(RECEIVERS),
                   default=os.environ.get("CMFIX_RECEIVER") or "ublox",
                   help="ublox (default, or CMFIX_RECEIVER): UBX control and "
                        "per-signal carrier lock. nmea: any receiver sending "
                        "NMEA 4.10/4.11 GGA, GSA and GSV; it is not "
                        "controlled, so cold start and the correction input "
                        "are set up by hand.")
    p.add_argument("--iface", default="USB", choices=["USB", "UART1", "UART2"],
                   help="which of a u-blox receiver's own ports --port is "
                        "wired to (default USB)")
    p.add_argument("--configure", action="store_true",
                   help="set the receiver up for the measurement: correction "
                        "input on, the messages this reads on, NMEA and sensor "
                        "fusion off")
    p.add_argument("--keep-fusion", action="store_true", dest="keep_fusion",
                   help="leave sensor fusion alone")
    p.add_argument("--cold-start", action="store_true", dest="cold",
                   help="clear the receiver's time, ephemeris and position "
                        "first, so nothing carries over from the last run")
    p.add_argument("--no-corrections", action="store_true", dest="rf_only",
                   help="send none: measure the receiver on the RF alone")
    p.add_argument("--serve", metavar="[ADDR:]PORT",
                   help="also serve the corrections as an NTRIP caster, on the "
                        "same schedule, for a device with its own NTRIP "
                        "client. Loopback only unless you give an address: "
                        "there is no password.")
    when = p.add_mutually_exclusive_group(required=True)
    when.add_argument("--stamp",
                      help="file b200_replay.py --stamp writes; the RF start "
                           "is read from it")
    when.add_argument("--now", action="store_true",
                      help="treat the RF as having started at this moment")
    p.add_argument("--wait-stamp", type=int, default=300, dest="wait_stamp",
                   help="seconds to wait for the stamp to appear (default 300)")
    p.add_argument("--repeat", type=int, default=1,
                   help="passes over the capture, matching b200_replay.py "
                        "--repeat (0 = loop until Ctrl-C)")
    p.add_argument("--soak", action="store_true",
                   help="loop until Ctrl-C and report every lap. Implies "
                        "--repeat 0; --hold and --duration are ignored")
    p.add_argument("--duration", type=float, default=0.0, metavar="SECONDS",
                   help="stop after this long (0 = the whole capture)")
    p.add_argument("--hold", type=float, default=0.0, metavar="SECONDS",
                   help="stop this long after the first FIXED, so every run "
                        "scores the same number of epochs. Pair it with "
                        "--duration as a ceiling for runs that never fix")
    p.add_argument("--min-band2", type=int, default=0, metavar="N",
                   help="stop early unless at least N band-2 satellites are "
                        "carrier-locked by --min-band2-by (8 works well). On "
                        "the reference rig, runs that converged had 14-19 by "
                        "t=24 s; one that never did sat at 2-5 with normal C/N0")
    p.add_argument("--min-band2-by", type=float, default=60.0,
                   metavar="SECONDS", help="when to apply --min-band2 (default "
                                           "60; band 2 lags band 1)")
    p.add_argument("--min-band1-by", type=float, default=40.0,
                   metavar="SECONDS", help="with --min-band2, stop if band 1 "
                                           "has no carrier lock by now "
                                           "(default 40)")
    p.add_argument("--ab", metavar="LIST",
                   help="compare attenuator settings inside one session, e.g. "
                        "--ab 28,25: fix once, then alternate and score each "
                        "dwell. Needs --repeat 0 on both programs unless the "
                        "capture is long enough")
    p.add_argument("--ab-dwell", type=float, default=25.0, metavar="SECONDS")
    p.add_argument("--ab-settle", type=float, default=5.0, metavar="SECONDS",
                   help="start of each dwell left out of the score (default 5)")
    p.add_argument("--ab-cycles", type=int, default=3)
    p.add_argument("--ab-warmup", type=float, default=CONCLUSIVE_S,
                   metavar="SECONDS", help="give up if there is no fix by now "
                                           f"(default {CONCLUSIVE_S:.0f})")
    p.add_argument("--silence-limit", type=float, default=30.0,
                   dest="silence_limit", metavar="SECONDS",
                   help="stop if the receiver sends nothing for this long "
                        "(default 30)")
    p.add_argument("--no-attenuator", action="store_true", dest="no_atten",
                   help="there is no programmable attenuator to read")
    p.add_argument("--log", help="write one row per epoch to this CSV, for "
                                 "compare_runs.py")
    p.add_argument("--dry-run", action="store_true", dest="dry",
                   help="check the capture, print the schedule and exit; opens "
                        "no serial port")
    p.set_defaults(ab_settings=[])
    a = p.parse_args()
    if a.receiver not in RECEIVERS:
        p.error(f"CMFIX_RECEIVER must be one of {', '.join(sorted(RECEIVERS))}"
                f", not {a.receiver!r}")
    if a.ab:
        try:
            a.ab_settings = [float(x) for x in a.ab.split(",")]
        except ValueError:
            p.error(f"--ab needs numbers separated by commas, got {a.ab!r}")
        if len(set(a.ab_settings)) < 2:
            p.error("--ab needs at least two different settings")
        if a.ab_dwell <= a.ab_settle:
            p.error("--ab-dwell must be longer than --ab-settle")
    if a.serve and a.rf_only:
        p.error("--serve has nothing to send with --no-corrections")
    if a.soak:
        a.repeat, a.hold, a.duration = 0, 0.0, 0.0
    return a


def rf_length(load_dir, meta):
    """Seconds of RF in one pass: the shorter leg, as b200_replay.py plays it."""
    bps = {"sc16": 4, "sc8": 2}[meta["fmt"]]
    return min(os.path.getsize(os.path.join(load_dir, leg["file"])) // bps
               / leg["rate_sps"] for leg in meta["legs"])


def load_run(a):
    """(format or None, [(t, bytes)], offset, pass length) for a capture."""
    try:
        with open(os.path.join(a.load, "run.json")) as f:
            meta = json.load(f)
        pass_s = rf_length(a.load, meta)
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(f"cannot use {a.load}: {type(exc).__name__}: {exc}")
    if a.rf_only:
        print(f"[log ] RF only: no corrections, {pass_s:.1f} s per pass")
        return None, [], 0.0, pass_s, None
    path = os.path.join(a.load, "corrections.jsonl")
    if not os.path.exists(path):
        sys.exit(f"no {path}. Use --no-corrections to measure the RF alone")
    header, recs = load_log(path)
    if not recs:
        sys.exit("the correction log holds no records")
    fmt = (header or {}).get("format", "UNKNOWN")
    offset, err = resolve_offset(meta, header)
    if err:
        sys.exit(f"[algn] {err}")
    span = recs[-1][0] - recs[0][0]
    nbytes = sum(len(d) for _, d in recs)
    print(f"[log ] {len(recs)} records, {nbytes:,} bytes of {fmt} over "
          f"{span:.0f} s; RF {pass_s:.1f} s per pass")
    print(f"[algn] corrections started {offset:+.3f} s relative to the first "
          f"RF sample")
    return fmt, recs, offset, pass_s, (header or {}).get("mount")


def discard_stamp(path):
    """Remove the stamp of an earlier replay, before waiting for a new one:
    it would align the corrections to a start long past."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        sys.exit(f"[algn] cannot remove the old stamp {path}: {exc}")
    print("[algn] removed the stamp of an earlier replay. If the RF is already "
          "playing, stop it and")
    print("[algn] start it again when this program says it is waiting")


def wait_for_stamp(a, rx, pass_s):
    """Wall-clock time of the first RF sample, from b200_replay.py's stamp."""
    for i in range(a.wait_stamp):
        if os.path.exists(a.stamp):
            break
        print(f"\r[algn] waiting for {a.stamp} — start the RF replay now "
              f"({a.wait_stamp - i}s) ...", end="", flush=True)
        try:
            rx.drain(1.0)
        except serial.SerialException as exc:
            print(f"\n[dead] lost the receiver's port: {exc}")
            sys.exit(2)
    else:
        sys.exit(f"\n[algn] {a.stamp} never appeared — is b200_replay.py "
                 f"running with --stamp?")
    with open(a.stamp) as f:
        st = json.load(f)
    if os.path.realpath(st["capture"]) != os.path.realpath(a.load):
        sys.exit(f"\n[algn] {a.stamp} belongs to another capture, "
                 f"{st['capture']}")
    rf_wall = datetime.fromisoformat(st["utc_first_sample"]).timestamp()
    age = time.time() - rf_wall
    print(f"\n[algn] RF start {st['utc_first_sample']} ({-age:+.1f} s from now)")
    if st["repeat"] and age > st["repeat"] * pass_s:
        sys.exit("[algn] that replay has already ended. Start it only once this "
                 "program says it is waiting")
    if age > 5:
        print(f"[algn] WARNING: the RF started {age:.0f} s ago, so the first "
              f"corrections go out late.")
        print("[algn]          Start this program first, then b200_replay.py")
    return rf_wall


def setup_receiver(a, fmt):
    """Open, reset and configure the receiver, before the RF starts.

    A cold start takes about 35 s. Doing it with the RF already running would
    put the first corrections that far behind, during the window the receiver
    is trying to converge in.
    """
    try:
        rx = RECEIVERS[a.receiver](a.port, a.baud, fusion_off=not a.keep_fusion)
    except serial.SerialException as exc:
        sys.exit(f"[live] cannot open {a.port}: {exc}")

    def check(when):
        alive, why = rx.alive()
        print(f"[live] {when}: receiver {'responding' if alive else 'SILENT'}"
              f" — {why}")
        if not alive:
            rx.close()
            print("[live] unplug and replug its USB cable, then try again")
            sys.exit(2)
    check("at start")
    rx.iface = a.iface
    if a.configure:
        rx.prepare()
    if a.cold and rx.cold_start():
        check("after the cold start")
    if a.configure:
        if not rx.configure(fmt, a.iface):
            rx.close()
            sys.exit("[cfg ] stopping: the receiver would discard every "
                     "correction")
        rx.audit()
    return rx


def refix(st):
    """How a lap recovered from the wrap, for printing."""
    if not st["lost"]:
        return "kept"
    return "NEVER" if st["ttf"] is None else f"{st['ttf']:.0f} s"


class Run:
    """Counters and outcome of one measurement."""

    def __init__(self):
        self.sent_n = self.sent_b = self.late_n = self.passes = 0
        self.max_late = 0.0
        self.laps = []
        self.aborted = self.dead = self.interrupted = False


def signal_gate(a, el, snap):
    """Why this run cannot succeed, as lines to print, or None.

    Carrier lock is the earliest sign of a doomed run. Code lock, which sets
    C/N0, tolerates phase noise; carrier lock does not. So C/N0 can look normal
    while band 2 never locks, and waiting does not fix that.
    """
    if el >= a.min_band1_by and snap["b1"] == 0:
        return [f"no band-1 carrier lock at t={el:.0f}s (C/N0 "
                f"{snap['b1_cno']:.1f} dB-Hz). Check, in order:",
                "  1. the attenuator setting (it may return to maximum after a "
                "power cycle)",
                "  2. the L1 coax, from the radio through the combiner to the "
                "receiver",
                "  3. the L1 leg in the RF log"]
    if el >= a.min_band2_by and snap["b2"] < a.min_band2:
        return [f"band 1 has {snap['b1']} carrier locks but band 2 only "
                f"{snap['b2']} at t={el:.0f}s (needs {a.min_band2}).",
                "Check the L2 coax and level, and that the receiver has its L2 "
                "signals enabled.",
                "If both are fine, let the radios and the reference warm up "
                "and try again."]
    return None


def measure(a, rx, mon, stop_evt, caster, events, rf_wall, pass_s):
    """Send every correction at its time and watch the receiver."""
    run = Run()
    t_run = mon.t0
    gate_done = not a.min_band2
    warned_nosig = False
    last_print = 0.0
    print("\n  elapsed   sent      fix        carrSoln  band1/band2  "
          "cor(rx/used)  late")
    print("  " + "-" * 78)
    try:
        while not stop_evt.is_set():
            pass_base = rf_wall + run.passes * pass_s
            for t, d in events:
                delay = pass_base + t - time.time()
                if delay > 0:
                    stop_evt.wait(delay)
                if stop_evt.is_set():
                    break
                if d:
                    if -delay > 1.0:
                        run.late_n += 1
                    run.max_late = max(run.max_late, -delay)
                    try:
                        rx.write(d)
                    except serial.SerialException as exc:
                        print(f"\n[dead] cannot write to the receiver: {exc}")
                        run.dead = True
                        break
                    if caster:
                        caster.broadcast(d)
                    run.sent_b += len(d)
                    run.sent_n += 1
                el = time.time() - t_run
                snap = mon.snapshot()
                if a.duration and el >= a.duration:
                    print(f"\n[dur ] reached --duration {a.duration:.0f}s")
                    stop_evt.set()
                    break
                ff = snap["first_fixed"]
                if a.hold and ff is not None and el >= ff + a.hold:
                    print(f"\n[hold] {a.hold:.0f}s past the first fix at "
                          f"{ff:.0f}s — done")
                    stop_evt.set()
                    break
                if snap["silent_for"] > a.silence_limit:
                    print(f"\n[dead] nothing from the receiver for "
                          f"{snap['silent_for']:.0f}s. Unplug and replug its "
                          f"USB")
                    print(f"[dead] cable and check it {rx.alive_test} before "
                          f"the next run. A signal that is too")
                    print("[dead] strong can cause this: raise the "
                          "attenuation.")
                    run.dead = True
                    break
                if not gate_done:
                    why = signal_gate(a, el, snap)
                    if why:
                        print()
                        for line in why:
                            print(f"[gate] {line}")
                        run.aborted = True
                        break
                    gate_done = el >= max(a.min_band1_by, a.min_band2_by)
                if el > 45 and not warned_nosig and snap["b1_any"] == 0:
                    warned_nosig = True
                    print(f"\n[nosig] {el:.0f}s in and the receiver tracks no "
                          f"usable signal. Check the")
                    print("[nosig] attenuator setting, that the RF replay is "
                          "running, and the coax.")
                if el - last_print >= 2.0:
                    last_print = el
                    s = snap
                    print(f"  {el:7.1f}s {run.sent_b:7,}B  "
                          f"{FIX.get(s['fix'],'?'):9s} "
                          f"{CARR.get(s['carr'],'?'):9s} "
                          f"{n_or_dash(s['b1'], '2d')}/"
                          f"{n_or_dash(s['b2'], '<2d')}  "
                          f"{s['b1_cno']:4.1f}/{s['b2_cno']:<4.1f}  "
                          f"{n_or_dash(s['cor_msgs'], '5d')}/"
                          f"{n_or_dash(s['cor_used'], '<5d')} "
                          f"{run.late_n:5d}", flush=True)
            if run.dead or run.aborted:
                stop_evt.set()
            # The last tick comes up to a second before the RF wraps.
            stop_evt.wait(max(pass_base + pass_s - time.time(), 0))
            run.passes += 1
            st = mon.lap_stats(pass_base - t_run,
                               min(pass_base + pass_s, time.time()) - t_run)
            run.laps.append((run.passes, st))
            if a.repeat and run.passes >= a.repeat:
                break
            if st and not stop_evt.is_set():
                print(f"  --- lap {run.passes}: FIXED {st['fixed']*100:5.1f}% "
                      f"of {st['epochs']:4d} epochs, fix after the wrap: "
                      f"{refix(st)} ---")
    except KeyboardInterrupt:
        print("\n[stop] interrupted")
        run.interrupted = True
    return run


def report_laps(laps):
    ok = [(n, st) for n, st in laps if st]
    print("\nper-lap summary")
    print("  lap   epochs   FIXED    re-fix after the wrap")
    for n, st in ok:
        print(f"  {n:>3}   {st['epochs']:>6}   {st['fixed']*100:5.1f}%   "
              f"{refix(st):>7}")
    if len(ok) >= 4:
        # Opening and closing thirds rather than first against last, so one
        # bad lap does not read as a trend.
        k = max(1, len(ok) // 3)
        head = sum(st["fixed"] for _, st in ok[:k]) / k
        tail = sum(st["fixed"] for _, st in ok[-k:]) / k
        print(f"  first {k} lap(s) {head*100:.1f}%, last {k} {tail*100:.1f}%: "
              + ("DEGRADING — look at temperature first"
                 if head - tail > 0.05 else "stable"))


def report_ab(windows, mon):
    with mon.lock:
        samples = list(mon.carr_samples)
    res = score_ab_windows(windows, samples, mon.t0)
    print("\nA/B — FIXED fraction per dwell (settle time left out)")
    print(f"{'cycle':>5} {'dB':>6} {'epochs':>7} {'FIXED':>8}")
    for d in res["dwells"]:
        f = "no data" if d["fixed"] is None else f"{d['fixed']*100:.1f}%"
        print(f"{d['cycle']:5d} {d['db']:6g} {d['epochs']:7d} {f:>8}")
    for x in res["summary"]:
        print(f" mean {x['db']:6g} {x['dwells']:3d} dwells {x['mean']:6.1f}%  "
              f"(spread {x['spread']:.1f} points)")
    v = res["verdict"]
    if v and v["decisive"]:
        print(f"RESULT: {v['best']:g} dB leads by {v['gap']:.1f} points, more "
              f"than the {v['noise']:.1f} that scatter explains.")
    elif v and not v["repeated"]:
        print(f"RESULT: {v['best']:g} dB leads by {v['gap']:.1f} points, but a "
              f"setting was scored only once, so")
        print("        the scatter is unknown. Use --ab-cycles 2 or more.")
    elif v:
        print(f"RESULT: no difference. {v['best']:g} dB leads by "
              f"{v['gap']:.1f} points and scatter explains {v['noise']:.1f}.")
        print("        To separate them raise --ab-cycles, not --ab-dwell.")
    print("This compares how each level HOLDS a fix, not cold-start "
          "acquisition.")


def verdict(a, run, s, mon, el):
    """The last lines of the summary."""
    if run.dead:
        return ["the receiver stopped responding. This is not a measurement."]
    if run.aborted:
        return ["stopped early, see the [gate] lines above. This is not a "
                "measurement."]
    if s["first_fixed"] is not None:
        return ["the receiver reached RTK FIXED on the replayed signal and "
                "corrections."]
    if a.rf_only:
        if s["first_3d"] is not None:
            return ["the receiver navigated on the replayed signal (3D fix)."]
        out = ["no 3D fix."]
        if el < 60:
            out.append("A cold receiver needs 30 s or more of signal to "
                       "decode the orbits, so a capture")
            out.append("this short can show acquisition only.")
        return out
    out = ["FLOAT but never FIXED." if s["first_float"] is not None
           else "never FLOAT or FIXED."]
    if el < CONCLUSIVE_S:
        return out + [
            f"INCONCLUSIVE: the run lasted {el:.0f} s, and time to FIXED has "
            f"ranged 60-355 s on the",
            f"reference rig. Use {CONCLUSIVE_S:.0f} s or more."]
    if s["first_float"] is None:
        if not mon.corrections:
            return out + ["This receiver does not report the corrections it "
                          "takes in. Check on it that it",
                          "accepts this format on this port."]
        if not s["cor_msgs"]:
            return out + ["The receiver took in no corrections (RXM-COR 0): "
                          "wrong port, or the format is off."]
        return out + ["Corrections arrive but do not help: check the "
                      "alignment offset above, and whether the",
                      "stream is encrypted."]
    if not mon.carrier_lock:
        return out + ["This receiver does not report carrier lock: check on it "
                      "that both bands are tracked."]
    story = band2_story(s["n2_run"], s["n2_peak"])
    if story == "collapsed":
        return out + [
            f"Band 2 was tracked ({s['n2_peak']} satellites at peak) and then "
            f"lost, so the L2 leg did arrive.",
            "Look for underflows or a lost lock in the RF log, then for a "
            "marginal L2 level."]
    if story == "absent":
        return out + [
            "Band 2 was never tracked, and FIXED needs both bands. Check the "
            "L2 coax and level, and",
            "that the receiver has its L2 signals enabled."]
    return out + ["Both bands are tracked and corrections are in use, so the "
                  "ambiguities do not resolve.",
                  "Look for underflows in the RF log. A capture recorded with "
                  "a fixed GGA on a moving",
                  "vehicle also does this, because the baseline grows."]


def report(a, run, mon, caster, ab_windows):
    """Print the summary."""
    s = mon.snapshot()
    f_any, f_fixed = mon.duty()
    el = time.time() - mon.t0

    def when(v):
        return "never" if v is None else f"{v:.1f} s"

    print("\n" + "=" * 74)
    if len(run.laps) > 1:
        report_laps(run.laps)
        print()
    if caster:
        print(f"caster        : {caster.peak} client(s) at peak, "
              f"{caster.served_b:,} bytes served"
              + ("  <- NO CLIENT EVER CONNECTED" if not caster.peak else ""))
    if not a.rf_only:
        print(f"replayed      : {run.sent_n} records, {run.sent_b:,} bytes, "
              f"{run.passes} pass(es); {run.late_n} late, worst "
              f"{run.max_late:.1f} s")
        if mon.corrections:
            print(f"RXM-COR       : {s['cor_msgs']} seen, {s['cor_used']} used, "
                  f"{s['cor_notused']} not used, {s['cor_err']} erroneous"
                  + (f", {s['cor_encrypted']} ENCRYPTED "
                     f"({s['cor_decrypted']} decrypted)"
                     if s["cor_encrypted"] else ""))
        else:
            print("corrections   : not reported by this receiver; FLOAT and "
                  "FIXED below show their effect")
    print(f"final         : fix={FIX.get(s['fix'],'?')} "
          f"carrSoln={CARR.get(s['carr'],'?')} numSV={s['numSV']}")
    if mon.carrier_lock:
        print(f"carrier       : band1 {s['n1_run']:.1f}, band2 "
              f"{s['n2_run']:.1f} satellites carrier-locked (run mean)")
        if s["n2_peak"] > max(2, 2 * s["n2_run"]):
            print(f"                band2 PEAKED at {s['n2_peak']}, "
                  f"{s['n2_peak_frac'] * 100:.0f}% of the way in, then faded")
    print(f"C/N0          : band1 {s['b1_run']:.1f}, band2 {s['b2_run']:.1f} "
          f"dB-Hz (run mean of epoch medians)")
    if mon.corrections and s["sp_run"]:
        print(f"per-signal    : {s['sp_run']*100:.0f}% of measurements had "
              f"SPARTN corrections applied")
    print("-" * 74)
    # run_cmfix.sh, repeat_cmfix.sh and sweep_level.sh read "run length",
    # "time to FIXED" and "FIXED after".
    print(f"run length    : {el:.0f} s")
    print(f"time to 3D    : {when(s['first_3d'])}")
    print(f"time to FLOAT : {when(s['first_float'])}")
    print(f"time to FIXED : {when(s['first_fixed'])}")
    if mon.series and el >= 10:
        print("-" * 74)
        print("  t(s)   fix       carrSoln   numSV  band1  band2")
        for cp in (10, 30, 60, 120, 180, 300, 450, 600):
            row = [r for r in mon.series if r[0] <= cp][-1:]
            if row and cp <= el:
                r = row[0]
                print(f"  {cp:4d}   {FIX.get(r[1],'?'):9s} "
                      f"{CARR.get(r[2],'?'):9s} {str(r[3] or 0):>5s}  "
                      f"{n_or_dash(r[4], '5d')}  {n_or_dash(r[5], '5d')}")
        print("-" * 74)
    print(f"held FLOAT+   : {f_any*100:.1f}% of {s['n_carr']} epochs")
    print(f"held FIXED    : {f_fixed*100:.1f}% of {s['n_carr']} epochs "
          f"(includes the acquisition period)")
    d_after, n_after = mon.duty_after_fix()
    if d_after is not None:
        print(f"FIXED after   : {d_after*100:.1f}% of the {n_after} epochs from "
              f"the first fix on  <- use this to compare runs")
    if ab_windows:
        report_ab(ab_windows, mon)
    # How long a fix was claimed does not say whether it was right.
    cols = CSV_HEADER.split(",")
    rows = [compare_runs.from_csv(dict(zip(cols, r))) for r in mon.series]
    if compare_runs.segments(rows):
        print("-" * 74)
        compare_runs.position_report([("this run", rows)])
    print("=" * 74)
    lines = verdict(a, run, s, mon, el)
    print(f"VERDICT: {lines[0]}")
    for line in lines[1:]:
        print(f"         {line}")


def write_csv(path, series):
    try:
        with open(path, "w") as f:
            f.write(CSV_HEADER + "\n")
            for row in series:
                f.write(",".join("" if v is None else str(v) for v in row)
                        + "\n")
        print(f"per-epoch series written to {path} ({len(series)} rows)")
    except OSError as exc:
        print(f"could not write {path}: {exc}")


def main():
    a = parse_args()
    fmt, recs, offset, pass_s, mount = load_run(a)
    if a.min_band2 and not RECEIVERS[a.receiver].carrier_lock:
        print(f"[gate] --min-band2 ignored: the {a.receiver} adapter cannot "
              f"see carrier lock")
        a.min_band2 = 0
    events = make_events(recs, offset, pass_s)
    if a.dry:
        print("[dry ] first records, seconds after the first RF sample:")
        for t, d in [e for e in events if e[1]][:10]:
            print(f"       {t:9.3f}  {len(d):5d} B")
        return 0

    raise_on_stop()
    stop_evt = threading.Event()
    caster = rx = mon = None
    try:
        if a.serve:
            caster = Caster(*parse_serve(a.serve), mount, fmt)
            caster.listen()
            caster.start()
        if a.stamp:
            discard_stamp(a.stamp)
        if not a.no_atten:
            report_level()
        rx = setup_receiver(a, fmt)
        rf_wall = wait_for_stamp(a, rx, pass_s) if a.stamp else time.time()
        mon = Monitor(rx, stop_evt)
        mon.start()
        ab_windows = []
        if a.ab_settings:
            total = len(a.ab_settings) * a.ab_cycles * a.ab_dwell
            print(f"[ab  ] {a.ab} dB, {a.ab_cycles} cycles of {a.ab_dwell:.0f}s "
                  f"= {total:.0f}s once fixed")
            threading.Thread(
                target=ab_scheduler, daemon=True,
                args=(a.ab_settings, a.ab_dwell, a.ab_settle, a.ab_cycles,
                      a.ab_warmup, mon, stop_evt, ab_windows)).start()
        run = measure(a, rx, mon, stop_evt, caster, events, rf_wall, pass_s)
        stop_evt.set()
        if caster:
            caster.stop()
        report(a, run, mon, caster, ab_windows)
        return 2 if run.dead else 0
    except KeyboardInterrupt:
        print("\n[stop] interrupted before the measurement started")
        return 130
    finally:
        stop_evt.set()
        if mon is not None:
            mon.join(timeout=3)             # stop reading before writing
            # Before anything else can fail: it is the only copy of the run.
            if a.log and mon.series:
                write_csv(a.log, mon.series)
        if rx is not None:
            if a.configure:
                try:
                    rx.quiet()
                except Exception as exc:
                    print(f"[quiet] could not quiet the receiver: {exc}")
            rx.close()


if __name__ == "__main__":
    sys.exit(main())
