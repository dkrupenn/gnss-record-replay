#!/usr/bin/env python3
"""test_replay.py — b200_replay.py end to end against simulated radios."""

import contextlib
import io
import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "simulated")]
import uhd                                                     # noqa: E402
import b200_replay as P                                        # noqa: E402

RATE = 1e6


def capture(root, n=(300_000, 300_000), fmt="sc16", **meta):
    """A capture directory with random samples; returns the two legs' data."""
    os.makedirs(root, exist_ok=True)
    rng = np.random.default_rng(1)
    dtype = np.uint32 if fmt == "sc16" else np.uint16
    legs, data = [], []
    for leg, freq, k in zip(("L1", "L2"), (1584.5e6, 1223e6), n):
        d = rng.integers(0, np.iinfo(dtype).max, k, dtype=dtype)
        d.tofile(os.path.join(root, f"{leg}.{fmt}"))
        data.append(d)
        legs.append({"leg": leg, "file": f"{leg}.{fmt}", "freq_hz": freq,
                     "rate_sps": RATE, "samples": k})
    run = {"status": "complete", "fmt": fmt, "mcr": RATE, "legs": legs,
           "measured_offset_ns": 0.0, **meta}
    with open(os.path.join(root, "run.json"), "w") as f:
        json.dump(run, f)
    return data


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cap = os.path.join(tmp.name, "cap")
        self.stamp = os.path.join(tmp.name, "stamp.json")
        uhd.RADIOS.clear()
        real_sleep = time.sleep
        for p in (mock.patch.dict(uhd.FAULTS, clear=True),
                  mock.patch.object(P, "CHUNK", 50_000),
                  mock.patch.object(uhd, "MAX_ACCEPT", 7_777),
                  # 1.5 periods of the simulated 1PPS
                  mock.patch.object(P.radio.time, "sleep",
                                    lambda s: real_sleep(min(s, 0.075)))):
            p.start()
            self.addCleanup(p.stop)
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, s, signal.getsignal(s))
        # Ignored when a script starts the tests in the background.
        signal.signal(signal.SIGINT, signal.default_int_handler)

    def play(self, *extra):
        argv = ["b200_replay.py", "--serials", "A,B", "--load", self.cap,
                "--gains", "10,20", "--lead", "0.3", "--stamp", self.stamp,
                "--queue-depth", "4", *extra]
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(out):
            try:
                P.main()
                code = 0
            except SystemExit as exc:
                code = exc.code or 0
        self.out = out.getvalue() + (code if isinstance(code, str) else "")
        return 1 if isinstance(code, str) else code

    def played(self):
        return [np.concatenate(uhd.RADIOS[s].played or [np.empty(0)])
                for s in "AB"]


class TestReplay(Base):
    def test_every_sample_goes_out_once_from_one_start_time(self):
        data = capture(self.cap)
        t_before = time.time()
        self.assertEqual(self.play(), 0, self.out)
        for got, want in zip(self.played(), data):
            np.testing.assert_array_equal(got, want)
        a, b = uhd.RADIOS["A"], uhd.RADIOS["B"]
        self.assertEqual(a.t0, b.t0)
        self.assertTrue(a.ended and b.ended, "a burst was never ended")
        self.assertEqual((a.freq, b.freq, a.gain, b.gain),
                         (1584.5e6, 1223e6, 10, 20))
        self.assertIn("clean", self.out)
        with open(self.stamp) as f:
            st = json.load(f)
        self.assertEqual((st["pass_s"], st["repeat"]), (0.3, 1))
        first = P.datetime.fromisoformat(st["utc_first_sample"]).timestamp()
        self.assertGreater(first, t_before)
        # The stamp must name the instant the radios were told to start at.
        self.assertAlmostEqual(first, a.base + a.t0, delta=0.05)

    def test_transmit_buffers_and_wire_format(self):
        capture(self.cap)
        self.assertEqual(self.play(), 0, self.out)
        a = uhd.RADIOS["A"]
        self.assertEqual(a.args["num_send_frames"], "1024")
        self.assertEqual(a.wire, "sc8")
        self.assertEqual(self.play("--wirefmt", "sc16"), 0, self.out)
        self.assertEqual(uhd.RADIOS["A"].wire, "sc16")

    def test_sc8_capture(self):
        data = capture(self.cap, fmt="sc8", status="fragment")
        self.assertEqual(self.play(), 0, self.out)
        np.testing.assert_array_equal(self.played()[1], data[1])
        self.assertNotIn("WARNING", self.out)

    def test_looping_legs_of_unequal_length_stay_in_step(self):
        data = capture(self.cap, n=(200_000, 170_000))
        self.assertEqual(self.play("--repeat", "3"), 0, self.out)
        for got, want in zip(self.played(), data):
            np.testing.assert_array_equal(got, np.tile(want[:170_000], 3))
        self.assertIn("differ in length", self.out)

    def test_underflow_is_reported_with_its_time_and_fails(self):
        capture(self.cap, n=(900_000, 900_000))
        uhd.FAULTS["B"] = {"underflow": 500_000}
        self.assertEqual(self.play(), 1)
        self.assertRegex(self.out, r"radio underflow 1 on L2 at t\+0\.\d+s")
        self.assertIn("FATAL: L2 underflowed", self.out)
        self.assertNotIn("clean", self.out)

    def test_a_missed_start_stops_the_replay(self):
        capture(self.cap, n=(5_000_000, 5_000_000))
        uhd.FAULTS["A"] = {"late": True}
        self.assertEqual(self.play(), 1)
        self.assertIn("missed its timed start", self.out)
        self.assertLess(len(self.played()[1]), 5_000_000)

    def test_a_radio_that_stops_accepting_is_an_error(self):
        capture(self.cap)
        uhd.FAULTS["A"] = {"stall": 100_000}
        with mock.patch.object(P.tx_sender, "__defaults__", (0.2,)):
            self.assertEqual(self.play(), 1)
        self.assertIn("accepted nothing", self.out)

    def test_a_long_lead_is_not_a_stall(self):
        capture(self.cap)
        with mock.patch.object(P.tx_sender, "__defaults__", (0.2,)):
            self.assertEqual(self.play("--lead", "2.5"), 0, self.out)

    def test_lost_lock_is_reported(self):
        capture(self.cap, n=(400_000, 400_000))
        uhd.FAULTS["B"] = {"unlock": True}
        with mock.patch.object(P, "SENSOR_PERIOD_S", 0.0):
            self.play()
        self.assertIn("L2 lo_locked went False", self.out)

    def test_ctrl_c_ends_a_loop_cleanly(self):
        capture(self.cap)
        threading.Timer(1.5, os.kill, (os.getpid(), signal.SIGINT)).start()
        self.assertEqual(self.play("--repeat", "0"), 130, self.out)
        self.assertTrue(uhd.RADIOS["A"].ended and uhd.RADIOS["B"].ended)
        self.assertNotIn("FATAL", self.out)

    def test_a_stale_stamp_never_survives_a_failed_start(self):
        capture(self.cap)
        with open(self.stamp, "w") as f:
            f.write("{}")
        with mock.patch.object(P.radio, "open_usrps",
                               side_effect=SystemExit("No devices found")):
            self.assertEqual(self.play(), 1)
        self.assertFalse(os.path.exists(self.stamp))


class TestRefusals(Base):
    def refused(self, why, *extra):
        self.assertEqual(self.play(*extra), 1)
        self.assertIn(why, self.out)
        self.assertEqual(uhd.RADIOS, {}, "a radio was opened")

    def test_offset_between_the_legs(self):
        capture(self.cap, measured_offset_ns=479.0)
        self.refused("479.0 ns apart")

    def test_missing_leg_file(self):
        capture(self.cap)
        os.unlink(os.path.join(self.cap, "L2.sc16"))
        self.refused("missing leg file")

    def test_empty_leg(self):
        capture(self.cap, n=(1000, 0))
        self.refused("empty")

    def test_unknown_format(self):
        capture(self.cap, fmt="sc16")
        path = os.path.join(self.cap, "run.json")
        with open(path) as f:
            run = json.load(f)
        for key, bad, why in (("fmt", "fc32", "fc32"),
                              ("legs", run["legs"][:1], "two legs")):
            with self.subTest(key), open(path, "w") as f:
                json.dump({**run, key: bad}, f)
            self.refused(why)

    def test_no_capture(self):
        self.refused("cannot read")

    def test_gain_out_of_range(self):
        capture(self.cap)
        self.refused("--gains", "--gains", "95,10")


class TestReader(unittest.TestCase):
    def test_odd_sized_reads_never_split_a_sample(self):
        want = np.arange(5000, dtype=np.uint32)
        raw = want.tobytes()

        class Dribble(io.BytesIO):
            def readinto(self, b):
                return super().readinto(b[:min(len(b), 1021)])
        q, pool = P.queue.Queue(), P.queue.Queue()
        for _ in range(10):
            pool.put(np.empty(999, dtype=np.uint32))
        result = {}
        with mock.patch.object(P, "open", lambda *a, **k: Dribble(raw),
                               create=True):
            P.tx_reader("x", q, pool, np.uint32, 5000, 1, threading.Event(),
                        result, "L1")
        got = []
        while (item := q.get_nowait()) is not None:
            got.append(item[0][:item[1]])
        np.testing.assert_array_equal(np.concatenate(got), want)
        self.assertNotIn("L1_error", result)


if __name__ == "__main__":
    unittest.main()
