#!/usr/bin/env python3
"""test_measurement.py — what replay_corrections.py, compare_runs.py,
atten_sweep.py and the u-blox adapter conclude from what they are given.

No hardware: UBX messages are built with pyubx2, the attenuator is
simulated/hid.py."""

import ast
import base64
import contextlib
import io
import json
import os
import signal
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "simulated")]
from pyubx2 import UBXMessage, UBXReader                        # noqa: E402

import atten_sweep as A                                        # noqa: E402
import compare_runs as CR                                      # noqa: E402
import replay_corrections as R                                 # noqa: E402
import rudat                                                   # noqa: E402
import ublox_receiver as U                                     # noqa: E402

LAT, LON, H = 51.5, -0.25, 30.0


def quiet(fn, *a, **k):
    """(result, what it printed)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        r = fn(*a, **k)
    return r, out.getvalue()


def pvt(carr=2, fix=3, invalid=0, itow=1000, **kw):
    kw.setdefault("gnssFixOk", 1)
    return UBXMessage("NAV", "NAV-PVT", 0, iTOW=itow, fixType=fix, numSV=31,
                      lat=LAT, lon=LON, height=30000, hMSL=60000, hAcc=14,
                      vAcc=21, carrSoln=carr, invalidLlh=invalid, **kw)


def navsig(sigs):
    """sigs: (gnssId, svId, sigId, qualityInd, cno)."""
    kw = {"iTOW": 1000, "version": 0, "numSigs": len(sigs)}
    for i, (gn, sv, sg, q, cno) in enumerate(sigs, 1):
        kw.update({f"gnssId_{i:02d}": gn, f"svId_{i:02d}": sv,
                   f"sigId_{i:02d}": sg, f"cno_{i:02d}": cno,
                   f"qualityInd_{i:02d}": q})
    return UBXMessage("NAV", "NAV-SIG", 0, **kw)


class FakeUblox:
    """A serial port with a receiver behind it that ACKs CFG-VALSET."""

    def __init__(self, nak=(), chatter=b""):
        self.nak, self.chatter = nak, chatter
        self.rx, self.keys, self.closed, self.raw = b"", [], False, b""

    def write(self, data):
        self.raw += data
        _, msg = UBXReader(io.BytesIO(data), msgmode=1).read()
        if msg.identity == "CFG-VALSET":
            key = next(k for k in vars(msg) if k.startswith("CFG_"))
            self.keys.append((key, getattr(msg, key)))
            ok = not any(n in key for n in self.nak)
            self.rx += UBXMessage("ACK", "ACK-ACK" if ok else "ACK-NAK", 0,
                                  clsID=6, msgID=0x8A).serialize()

    def read(self, n):
        r, self.rx = self.rx[:n], self.rx[n:]
        return r or self.chatter

    def flush(self): pass
    reset_input_buffer = flush

    def close(self):
        self.closed = True


class TestUbloxAdapter(unittest.TestCase):
    def configure(self, fmt, **port):
        dev = FakeUblox(**port)
        ok, out = quiet(U.configure, dev, fmt)
        return dev, ok, out

    def test_enables_the_input_protocol_the_capture_needs(self):
        for fmt, key in (("SPARTN", "CFG_USBINPROT_SPARTN"),
                         ("RTCM3", "CFG_USBINPROT_RTCM3X")):
            dev, ok, _ = self.configure(fmt)
            self.assertTrue(ok)
            self.assertIn((key, 1), dev.keys)
            self.assertIn(("CFG_NAVHPG_DGNSSMODE", 3), dev.keys)

    def test_a_refused_input_protocol_stops_the_run(self):
        _, ok, out = self.configure("SPARTN", nak=("INPROT",))
        self.assertFalse(ok)
        self.assertIn("HPS 1.30", out)
        # A receiver without an IMU has no fusion key; that is no reason to.
        _, ok, out = self.configure("RTCM3", nak=("SFCORE",))
        self.assertTrue(ok)
        self.assertIn("REJECTED", out)

    def test_no_corrections_touches_no_input_protocol(self):
        dev, ok, _ = self.configure(None)
        self.assertTrue(ok)
        self.assertFalse([k for k, _ in dev.keys if "INPROT" in k])

    def test_unknown_format_is_refused(self):
        self.assertFalse(self.configure("UNKNOWN")[1])

    def test_a_receiver_that_never_pauses_does_not_hang_the_drain(self):
        dev = FakeUblox(chatter=b"x" * 100)
        t0 = time.time()
        U.drain(dev, limit=0.1)
        self.assertLess(time.time() - t0, 1.0)

    def test_cold_start_clears_every_section_and_reopens(self):
        before, fresh = FakeUblox(), FakeUblox()
        with mock.patch.object(U.serial, "Serial", lambda *a, **k: fresh):
            after, _ = quiet(U.cold_start, before, "/dev/x", 460800, wait=0)
        self.assertEqual(before.raw[:4], b"\xb5\x62\x06\x04", "not a CFG-RST")
        # Every section the receiver defines. Less keeps state: with the clock
        # kept, a run begins ahead of the signal it hears.
        self.assertEqual(int.from_bytes(before.raw[6:8], "little"), 0x81FF)
        self.assertEqual(before.raw[8], 0x02)
        self.assertTrue(before.closed)
        self.assertIs(after, fresh)

    def test_a_reset_that_cannot_be_sent_ends_the_run(self):
        dev = mock.Mock()
        dev.write.side_effect = OSError("gone")
        with self.assertRaises(SystemExit):
            quiet(U.cold_start, dev, "/dev/x", 460800, wait=0)

    def test_no_whole_mask_keyword(self):
        # pyubx2 drops a bitfield passed as one keyword and sends zero.
        for name in os.listdir(HERE):
            if name.endswith(".py"):
                with open(os.path.join(HERE, name), encoding="utf-8") as f:
                    tree = ast.parse(f.read())
                for n in ast.walk(tree):
                    if isinstance(n, ast.Call):
                        self.assertNotIn("navBbrMask",
                                         [k.arg for k in n.keywords], name)

    def test_band_comes_from_the_signal_not_the_satellite(self):
        got = U.nav_sig(navsig([(0, 5, 0, 7, 45), (0, 5, 3, 7, 40),
                                (2, 11, 5, 4, 38), (6, 3, 2, 5, 35),
                                (3, 19, 7, 6, 33)]))
        self.assertEqual([(s.band, s.locked) for s in got],
                         [(1, True), (2, True), (2, False), (2, True),
                          (2, True)])

    def test_position(self):
        lat, lon, h, hacc, vacc = U.pvt_position(pvt())
        self.assertAlmostEqual(lat, LAT, places=7)
        self.assertAlmostEqual(lon, LON, places=7)
        self.assertEqual((h, hacc, vacc), (30.0, 0.014, 0.021))
        # Blank, not zero: a zero would average in as a point off Africa.
        for bad in (pvt(invalid=1), pvt(fix=1)):
            self.assertEqual(U.pvt_position(bad), (None,) * 5)


class TestMonitor(unittest.TestCase):
    def setUp(self):
        self.mon = R.Monitor(None, threading.Event())

    def rows(self):
        cols = R.CSV_HEADER.split(",")
        for r in self.mon.series:
            self.assertEqual(len(r), len(cols))
        return [dict(zip(cols, r)) for r in self.mon.series]

    def test_a_row_carries_its_own_epochs_state(self):
        for c in (1, 2, 0):
            self.mon._nav_pvt(pvt(carr=c, itow=594284000, diffSoln=1,
                                  lastCorrectionAge=3))
        self.assertEqual([r["carrSoln"] for r in self.rows()], [1, 2, 0])
        r = self.rows()[0]
        self.assertEqual((r["itow_ms"], r["diffSoln"], r["corrAge"]),
                         (594284000, 1, 3))

    def test_lost_carrier_locks_are_counted_per_band(self):
        both = [(0, 5, 0, 7, 40), (0, 7, 0, 7, 40),
                (0, 5, 3, 7, 40), (0, 7, 3, 7, 40)]
        self.mon._nav_sig(navsig(both))
        self.mon._nav_pvt(pvt())
        self.mon._nav_sig(navsig(both[::2]))
        self.mon._nav_pvt(pvt())
        self.mon._nav_pvt(pvt())        # no NAV-SIG between: nothing lost
        self.assertEqual([(r["lost1"], r["lost2"]) for r in self.rows()],
                         [(0, 0), (1, 1), (0, 0)])

    def test_lap_stats_use_elapsed_seconds(self):
        # The soak report: laps of 10 s, FIXED from 4 s into each.
        self.mon.carr_samples = [(t, 2 if t % 10 >= 4 else 1)
                                 for t in range(30)]
        st = self.mon.lap_stats(10, 20)
        self.assertEqual((st["epochs"], st["fixed"], R.refix(st)),
                         (10, 0.6, "4 s"))
        self.assertIsNone(self.mon.lap_stats(100, 110))

    def test_the_old_fix_is_not_a_re_fix(self):
        def lap(*carr):
            self.mon.carr_samples = list(enumerate(carr))
            return R.refix(self.mon.lap_stats(0, 100))
        self.assertEqual(lap(2, 2, *[1] * 50, 2, 2), "52 s")
        self.assertEqual(lap(2, 2, *[1] * 50), "NEVER")
        self.assertEqual(lap(*[2] * 60), "kept")
        # Lost half way through: the wrap did not do that.
        self.assertEqual(lap(*[2] * 40, 1, 1, *[2] * 20), "kept")

    def test_only_a_position_counts_as_3d(self):
        for kw in ({"fix": 5}, {"fix": 3, "gnssFixOk": 0}, {"fix": 2}):
            self.mon._nav_pvt(pvt(carr=0, **kw))
            self.assertIsNone(self.mon.snapshot()["first_3d"], kw)
        self.mon._nav_pvt(pvt(carr=0, fix=4))
        self.assertIsNotNone(self.mon.snapshot()["first_3d"])

    def test_band2_story(self):
        for mean, peak, want in ((0.5, 14, "collapsed"), (0.0, 0, "absent"),
                                 (0.02, 2, "absent"), (15.3, 18, "present"),
                                 (1.0, 1, "present")):
            self.assertEqual(R.band2_story(mean, peak), want, (mean, peak))


class TestSchedule(unittest.TestCase):
    def test_offset_sign(self):
        meta = {"utc_rf_start": "2026-01-01T00:00:10+00:00",
                "corrections": {"started_utc": "2026-01-01T00:00:07.500+00:00"}}
        self.assertEqual(R.resolve_offset(meta, None), (-2.5, None))
        # A header alone is enough, and nothing at all is refused.
        head = {"started_utc": "2026-01-01T00:00:12+00:00"}
        del meta["corrections"]
        self.assertEqual(R.resolve_offset(meta, head), (2.0, None))
        self.assertIsNone(R.resolve_offset(meta, {})[0])

    def test_records_past_the_rf_are_dropped_and_ticks_fill_gaps(self):
        ev = R.make_events([(0.0, b"a"), (4.0, b"b"), (9.0, b"late")], 0.5, 8.0)
        self.assertEqual([e for e in ev if e[1]], [(0.5, b"a"), (4.5, b"b")])
        self.assertEqual([t for t, d in ev if not d], [float(i) for i in range(9)])
        self.assertEqual(ev, sorted(ev, key=lambda e: e[0]))

    def test_stamp_of_a_finished_replay_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "stamp.json")
            a = types.SimpleNamespace(wait_stamp=2, stamp=path, load=d)

            def stamp(age, repeat, cap=d):
                at = R.datetime.fromtimestamp(time.time() - age).astimezone()
                with open(path, "w") as f:
                    json.dump({"utc_first_sample": at.isoformat(), "pass_s": 60,
                               "repeat": repeat, "capture": cap}, f)
            rx = FakeRx()
            for args in ((120, 1), (0, 1, "/other")):
                stamp(*args)
                with self.assertRaises(SystemExit, msg=args):
                    quiet(R.wait_for_stamp, a, rx, 60)
            stamp(120, 0)                       # looping: still on the air
            rf, _ = quiet(R.wait_for_stamp, a, rx, 60)
            self.assertAlmostEqual(time.time() - rf, 120, delta=1)
            # What an earlier replay left behind goes before the wait begins,
            # and the port is read while waiting for the new one.
            quiet(R.discard_stamp, path)
            with self.assertRaisesRegex(SystemExit, "never appeared"):
                quiet(R.wait_for_stamp, a, rx, 60)
            self.assertEqual(rx.drained, 2)
            quiet(R.discard_stamp, path)        # nothing there: fine


    def test_an_old_stamp_goes_before_the_receiver_is_touched(self):
        with tempfile.TemporaryDirectory() as d:
            stamp = os.path.join(d, "stamp.json")
            with open(stamp, "w") as f:
                f.write("{}")
            argv = ["x", "--load", d, "--port", os.path.join(d, "none"),
                    "--stamp", stamp, "--no-attenuator"]
            for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                self.addCleanup(signal.signal, s, signal.getsignal(s))
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(R, "load_run", return_value=(
                        "RTCM3", [(0.0, b"x")], 0.0, 10.0, "M")), \
                    self.assertRaisesRegex(SystemExit, "cannot open"):
                quiet(R.main)
            self.assertFalse(os.path.exists(stamp))


class FakeRx:
    """A receiver for measure(): replays canned epochs, records writes."""

    carrier_lock = corrections = True
    alive_test = "answers"

    def __init__(self, epochs=(), fail_after=None):
        self.epochs, self.fail_after, self.sent = epochs, fail_after, []
        self.drained = 0

    def drain(self, seconds):
        self.drained += seconds

    def write(self, data):
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise R.serial.SerialException("device disconnected")
        self.sent.append(data)

    def read(self, stop_evt):
        for e in self.epochs:
            yield "epoch", e
        while not stop_evt.wait(0.05):
            pass


class TestMeasure(unittest.TestCase):
    EVENTS = [(0.0, b"one"), (0.1, b""), (0.2, b"two"), (0.4, b"")]

    def measure(self, rx, **opts):
        a = types.SimpleNamespace(
            repeat=1, duration=0, hold=0, silence_limit=30, min_band2=0,
            min_band1_by=0.1, min_band2_by=0.2, rf_only=False)
        a.__dict__.update(opts)
        stop = threading.Event()
        mon = R.Monitor(rx, stop)
        mon.start()
        run, out = quiet(R.measure, a, rx, mon, stop, None, self.EVENTS,
                         time.time() + 0.1, 0.5)
        stop.set()
        self.a, self.mon = a, mon
        return run, out

    def test_every_pass_sends_every_record(self):
        rx = FakeRx()
        t0 = time.time()
        run, _ = self.measure(rx, repeat=3)
        self.assertEqual(rx.sent, [b"one", b"two"] * 3)
        self.assertEqual((run.sent_n, run.late_n, run.passes), (6, 0, 3))
        self.assertAlmostEqual(time.time() - t0, 0.1 + 3 * 0.5, delta=0.3)

    def test_a_lap_ends_where_the_rf_wraps(self):
        with mock.patch.object(R.Monitor, "lap_stats", autospec=True,
                               return_value=None) as laps:
            self.measure(FakeRx(), repeat=3)
        spans = [c.args[1:] for c in laps.call_args_list]
        for k, (t0, t1) in enumerate(spans):
            self.assertAlmostEqual(t0, 0.1 + 0.5 * k, delta=0.05)
            self.assertAlmostEqual(t1 - t0, 0.5, delta=0.05)

    def test_a_dead_receiver_ends_an_endless_run(self):
        for rx, opts in ((FakeRx(fail_after=3), {}),
                         (FakeRx(), {"silence_limit": 0.3})):
            run, _ = self.measure(rx, repeat=0, **opts)
            self.assertTrue(run.dead)
            self.assertIn("stopped responding",
                          R.verdict(self.a, run, self.mon.snapshot(), self.mon,
                                    500)[0])

    def test_duration_and_hold(self):
        run, out = self.measure(FakeRx(), repeat=0, duration=0.8)
        self.assertIn("--duration", out)
        self.assertFalse(run.dead or run.aborted)
        fixed = U.nav_pvt(pvt(carr=2))
        run, out = self.measure(FakeRx([fixed]), repeat=0, hold=0.5)
        self.assertIn("[hold]", out)

    def test_gate_stops_a_run_without_band_2(self):
        run, out = self.measure(FakeRx(), repeat=0, min_band2=8)
        self.assertTrue(run.aborted)
        self.assertIn("no band-1 carrier lock", out)

    def test_short_runs_are_inconclusive_not_failed(self):
        run, _ = self.measure(FakeRx([U.nav_pvt(pvt(carr=1))]))
        s = self.mon.snapshot()
        self.assertIn("INCONCLUSIVE",
                      " ".join(R.verdict(self.a, run, s, self.mon, 300)))
        self.assertNotIn("INCONCLUSIVE",
                         " ".join(R.verdict(self.a, run, s, self.mon, 500)))
        self.a.rf_only = True
        self.assertIn("3D fix", R.verdict(self.a, run, s, self.mon, 60)[0])


class TestAb(unittest.TestCase):
    @staticmethod
    def win(db, cycle, t0):
        return {"db": float(db), "cycle": cycle, "t1": t0 + 25,
                "score_from": t0 + 5}

    def test_settle_time_is_not_scored(self):
        samples = [(t, 2 if t < 5 else 1) for t in range(25)]
        r = R.score_ab_windows([self.win(28, 1, 1000)], samples, 1000)
        self.assertEqual((r["dwells"][0]["fixed"], r["dwells"][0]["epochs"]),
                         (0.0, 20))

    def test_no_samples_is_not_zero(self):
        r = R.score_ab_windows([self.win(28, 1, 0)], [], 0)
        self.assertIsNone(r["dwells"][0]["fixed"])
        self.assertIsNone(r["verdict"])

    def score(self, fracs):
        wins, samples = [], []
        for i, (db, f) in enumerate(fracs):
            wins.append(self.win(db, i // 2 + 1, 25 * i))
            samples += [(25 * i + 5 + k, 2 if k < 20 * f else 1)
                        for k in range(20)]
        return R.score_ab_windows(wins, samples, 0)["verdict"]

    def test_a_gap_must_exceed_the_scatter(self):
        v = self.score([(28, 1.0), (25, 0.2), (28, 0.8), (25, 0.0)])
        self.assertEqual((v["best"], v["decisive"]), (28, True))
        v = self.score([(28, 1.0), (25, 0.9), (28, 0.4), (25, 0.3)])
        self.assertFalse(v["decisive"])
        # Steady dwells far apart are the clearest result there is.
        v = self.score([(28, 1.0), (25, 0.0), (28, 1.0), (25, 0.0)])
        self.assertEqual((v["best"], v["decisive"]), (28, True))
        # One epoch apart is not, and one dwell each measures no scatter.
        v = self.score([(28, 1.0), (25, 0.95), (28, 1.0), (25, 0.95)])
        self.assertFalse(v["decisive"])
        v = self.score([(28, 1.0), (25, 0.0)])
        self.assertEqual((v["decisive"], v["repeated"]), (False, False))

    def schedule(self, first_fixed, set_level):
        stop, wins = threading.Event(), []
        mon = mock.Mock()
        mon.snapshot.return_value = {"first_fixed": first_fixed}
        with mock.patch.object(R.rudat, "set_level", set_level):
            _, out = quiet(R.ab_scheduler, [28, 25], 0.02, 0.0, 2, 0.1, mon,
                           stop, wins)
        return stop.is_set(), [w["db"] for w in wins], out

    def test_schedule_alternates_and_then_ends_the_run(self):
        self.assertEqual(self.schedule(5.0, lambda db: db)[:2],
                         (True, [28, 25, 28, 25]))

    def test_never_fixed_ends_the_run(self):
        ended, wins, out = self.schedule(None, lambda db: db)
        self.assertEqual((ended, wins), (True, []))
        self.assertIn("never fixed", out)

    def test_a_level_that_was_not_set_is_not_scored(self):
        def fail(db):
            if db == 25:
                raise rudat.RudatError("unplugged")
        self.assertEqual(self.schedule(5.0, fail)[:2], (True, [28]))


class TestServe(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(R.parse_serve("2101"), ("127.0.0.1", 2101))
        self.assertEqual(R.parse_serve("192.168.1.50:2101"),
                         ("192.168.1.50", 2101))
        for bad in ("host", "1.2.3.4:", "x:99999"):
            with self.assertRaises(SystemExit, msg=bad):
                R.parse_serve(bad)

    def test_loopback(self):
        for h in ("localhost", "127.0.0.1", "127.0.1.1", "::1"):
            self.assertTrue(R.is_loopback(h), h)
        for h in ("0.0.0.0", "192.168.1.50", "no-such-host.invalid"):
            self.assertFalse(R.is_loopback(h), h)

    def client(self, request):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(s.close)
        s.sendall(request)
        return s

    def test_a_silent_client_does_not_hold_up_the_others(self):
        c = R.Caster("127.0.0.1", 0, "MNT", "RTCM3")
        quiet(c.listen)
        self.port = c.srv.getsockname()[1]
        c.start()
        self.addCleanup(c.stop)
        with contextlib.redirect_stdout(io.StringIO()):
            self.client(b"")                    # connects and says nothing
            table = self.client(b"GET / HTTP/1.0\r\n\r\n").recv(4096)
            self.assertIn(b"RTCM 3", table)
            s = self.client(b"GET /ANY HTTP/1.0\r\n\r\n")
            self.assertIn(b"200", s.recv(4096))
            for _ in range(50):
                if c.peak:
                    break
                time.sleep(0.05)
            c.broadcast(b"\xd3payload")
            self.assertEqual(s.recv(4096), b"\xd3payload")

    def test_a_taken_port_ends_the_run(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            c = R.Caster("127.0.0.1", busy.getsockname()[1], "M", "RTCM3")
            with self.assertRaises(SystemExit):
                c.listen()


class TestCompareRuns(unittest.TestCase):
    @staticmethod
    def run_rows(plan, speed=0.0, itow0=0, n=300):
        """plan: (t0, t1, metres north of the truth). FLOAT elsewhere."""
        rows = []
        for t in range(n):
            carr, dn = 1, 0.0
            for t0, t1, off in plan:
                if t0 <= t < t1:
                    carr, dn = 2, off
            rows.append({"t": float(t), "carr": carr, "h": H, "lon": LON,
                         "lat": LAT + (dn + speed * (t + itow0)) / 111_250.0,
                         "hacc": 0.014, "vacc": 0.021,
                         "itow": 1000.0 * (t + itow0)})
        return rows

    def report(self, *runs):
        lines = []
        bad = CR.position_report([(f"r{i}", r) for i, r in enumerate(runs)],
                                 out=lines.append)
        return bad, "\n".join(lines)

    def test_enu_scale(self):
        dn, de, du = CR.enu(LAT + 1e-6, LON, H, (LAT, LON, H))
        self.assertAlmostEqual(dn, 0.1113, places=3)
        self.assertEqual((de, du), (0.0, 0.0))

    def test_status_and_segments(self):
        rows = self.run_rows([(85, 189, 0), (200, 201, 0), (243, 246, 0)])
        first, after, _, drops = CR.status(rows)
        self.assertEqual((first, drops), (85.0, 3))
        self.assertAlmostEqual(after, 108 / 215)
        # One FIXED epoch alone is a flicker, not a solution.
        self.assertEqual([len(s) for s in CR.segments(rows)], [104, 3])

    def test_static_wrong_fix_is_flagged(self):
        bad, out = self.report(self.run_rows([(100, 300, 0)]),
                               self.run_rows([(170, 300, 0.01)]),
                               self.run_rows([(85, 189, .3), (243, 246, 0)]))
        self.assertEqual(bad, 1)
        [line] = [x for x in out.splitlines() if "DISAGREES" in x]
        self.assertIn("r2", line)
        self.assertIn("85.0", line)

    def test_moving_runs_that_agree_are_not_flagged(self):
        # Each run starts its own clock a little differently.
        runs = [self.run_rows([(60, 280, 0.0)], speed=15, itow0=k)
                for k in (0, 1, 3)]
        bad, out = self.report(*runs)
        self.assertEqual(bad, 0, out)
        self.assertIn("moving capture", out)

    def test_moving_wrong_fix_is_flagged(self):
        good = [self.run_rows([(60, 280, 0.0)], speed=15) for _ in range(2)]
        bad, out = self.report(*good, self.run_rows([(60, 100, 0.8),
                                                     (120, 280, 0)], speed=15))
        self.assertEqual(bad, 1, out)
        self.assertRegex(out, r"r2 +1 .*DISAGREES")

    def test_a_drive_fixed_only_at_stops_is_still_moving(self):
        rows = self.run_rows([(10, 40, 0), (200, 240, 0)])
        for r in rows[100:]:
            r["lat"] += 0.01
        self.assertIsNone(self.report(rows)[0])

    def test_one_moving_run_cannot_be_checked(self):
        bad, out = self.report(self.run_rows([(60, 280, 0)], speed=15))
        self.assertIsNone(bad)
        self.assertIn("Compare several runs", out)

    def test_no_position_is_none_not_zero(self):
        rows = self.run_rows([(100, 300, 0)])
        for r in rows:
            r["lat"] = None
        self.assertIsNone(self.report(rows)[0])

    def test_reads_the_csv_the_monitor_writes(self):
        mon = R.Monitor(None, threading.Event())
        for _ in range(3):
            mon._nav_pvt(pvt())
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "a.csv")
            quiet(R.write_csv, path, mon.series)
            rows, has_pos = CR.load(path)
            code, out = quiet(CR.main, [path, path])
            alone, _ = quiet(CR.main, [path])
        self.assertTrue(has_pos)
        self.assertEqual([len(s) for s in CR.segments(rows)], [3])
        self.assertEqual(code, 0, out)
        self.assertEqual(alone, 3, "one segment was called an agreement")


class Attenuator(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "atten.json")
        self.put(db=90.0)
        p = mock.patch.dict(os.environ, SIM_ATTEN=self.path)
        p.start()
        self.addCleanup(p.stop)

    def put(self, **state):
        with open(self.path, "w") as f:
            json.dump(state, f)

    def state(self):
        with open(self.path) as f:
            return json.load(f)


class TestRudat(Attenuator):
    def test_set_and_read_back(self):
        self.assertEqual(rudat.set_level(25.25), 25.25)
        self.assertEqual(rudat.get_level(), 25.25)

    def test_a_level_that_did_not_take_is_an_error(self):
        self.put(db=90.0, stuck=True)
        with self.assertRaisesRegex(rudat.RudatError, "reports 90 dB"):
            rudat.set_level(30)

    def test_out_of_range_and_off_grid(self):
        for db in (-1, 91, 25.1):
            with self.assertRaises(rudat.RudatError, msg=db):
                rudat.set_level(db)
        self.assertEqual(self.state()["db"], 90.0)

    def test_unplugged(self):
        os.unlink(self.path)
        with self.assertRaisesRegex(rudat.RudatError, "Cannot open"):
            rudat.get_level()


class TestAttenSweep(Attenuator):
    @staticmethod
    def row(db, cno1, cno2, agc=0.9, locks=12):
        return {"db": db, "seen": 9, "fix": 3, "agc": {1: agc, 2: agc},
                "cno": {1: cno1, 2: cno2}, "locks": {1: locks, 2: locks}}

    def test_suggests_the_weakest_setting_on_the_plateau_of_both_bands(self):
        rows = [self.row(50, 30, 25), self.row(40, 41, 36),
                self.row(30, 44, 40), self.row(27, 44.6, 41.6),
                self.row(25, 45, 42)]
        self.assertEqual(A.suggest(rows), 27)

    def test_too_strong_and_missing_band_2_never_win(self):
        self.assertIsNone(A.suggest([self.row(30, 44, 40, agc=0.8)]))
        r = self.row(30, 44, 40)
        r["locks"][2] = 0
        self.assertIsNone(A.suggest([r]))
        self.assertIsNone(A.suggest([]))

    def sweep(self, samples):
        ser = mock.Mock()
        with mock.patch.object(A, "sample", side_effect=samples):
            return A.sweep(ser, [40, 30, 20], 0, 0, 0)

    def test_stops_when_the_receiver_turns_its_gain_down(self):
        rest = self.row(0, None, None, agc=7020, locks=0)
        good = self.row(0, 44, 40, agc=6318)
        hot = self.row(0, 46, 43, agc=6318)
        hot["agc"][2] = 5600
        rows, out = quiet(self.sweep, [rest, good, hot])
        self.assertEqual([r["db"] for r in rows], [40, 30])
        self.assertAlmostEqual(rows[0]["agc"][1], 0.9)
        self.assertIn("TOO STRONG on band 2", out)
        self.assertEqual(self.state()["log"], [90, 40, 30], "20 dB was applied")

    def test_no_signal_is_not_too_strong(self):
        off = [self.row(0, None, None, agc=7020, locks=0) for _ in range(4)]
        rows, out = quiet(self.sweep, off)
        self.assertEqual([r["db"] for r in rows], [40, 30, 20])
        self.assertNotIn("TOO STRONG", out)

    def test_silent_receiver_is_not_a_weak_signal(self):
        silent = {**self.row(0, None, None, agc=None, locks=0), "seen": 0}
        with self.assertRaisesRegex(RuntimeError, "sends nothing"):
            quiet(self.sweep, [silent])

    def test_too_strong_never_advises_a_stronger_signal(self):
        weak, hot = self.row(40, None, None, locks=0), self.row(30, 46, 43, 0.7)
        for rows in ([hot], [self.row(30, None, None, 0.7, 0)], [weak, hot]):
            out = " ".join(A.no_suggestion(rows))
            self.assertIn("Do NOT lower", out)
            self.assertNotIn("L2 signals", out)
        self.assertIn("lower settings", " ".join(A.no_suggestion([weak])))

    def test_the_sweep_runs_with_sensor_fusion_off(self):
        dev = FakeUblox()
        with mock.patch.object(A.time, "sleep"):
            A.configure(dev, "USB", True)
        self.assertEqual(dev.keys[0], ("CFG_SFCORE_USE_SF", 0))

    def test_the_level_is_put_back_after_a_failure(self):
        def killed(sig):
            def f(*_):
                os.kill(os.getpid(), sig)
                time.sleep(1)
            return f
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.addCleanup(signal.signal, s, signal.getsignal(s))
        for effect in (RuntimeError("x"), killed(signal.SIGTERM),
                       killed(signal.SIGHUP)):
            with self.subTest(effect):
                signal.signal(signal.SIGHUP, signal.SIG_DFL)
                self.put_back(effect)

    def put_back(self, effect):
        self.put(db=55.0)
        argv = ["atten_sweep.py", "--port", "x", "--settings", "30,40"]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(A.serial, "Serial"), \
                mock.patch.object(A, "configure"), \
                mock.patch.object(A.subprocess, "run",
                                  return_value=mock.Mock(returncode=0)), \
                mock.patch.object(A, "sample", side_effect=effect), \
                mock.patch.object(A, "sweep", lambda ser, settings, *_:
                                  (rudat.set_level(settings[0]),
                                   A.sample())):
            with self.assertRaises(SystemExit):
                quiet(A.main)
        self.assertEqual(self.state()["log"], [40, 55])

    def test_sample_reads_both_bands(self):
        frames = navsig([(0, 5, 0, 7, 45), (0, 5, 3, 7, 40),
                         (0, 7, 0, 4, 30)]).serialize() + pvt().serialize()
        dev = FakeUblox()
        dev.rx = frames
        with mock.patch.object(A, "UBXReader", side_effect=lambda s, **k:
                               UBXReader(io.BytesIO(frames), **k)):
            r = A.sample(dev, 0.05)
        self.assertEqual((r["cno"], r["locks"], r["fix"]),
                         ({1: 45, 2: 40}, {1: 1, 2: 1}, 3))


class TestCorrectionLog(unittest.TestCase):
    def test_a_damaged_line_costs_that_line_only(self):
        good = json.dumps({"t": 1.0, "d": base64.b64encode(b"ok").decode()})
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl") as f:
            f.write('{"_header": "x", "format": "RTCM3"}\n' + good
                    + '\n{"t": 2.0, "d"\n')
            f.flush()
            (head, recs), out = quiet(R.load_log, f.name)
        self.assertEqual((head["format"], recs), ("RTCM3", [(1.0, b"ok")]))
        self.assertIn("line 3", out)


if __name__ == "__main__":
    unittest.main()
