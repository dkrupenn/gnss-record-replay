#!/usr/bin/env python3
"""test_recorder.py — b200_coherent.py end to end against simulated radios.

The fake radios model what matters for coherence: a clock that latches on a
1PPS edge (or never does), and a stream stamped with device time. PPS runs at
20 Hz here only to keep the tests quick."""

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import types
import unittest

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
RATE = 1e6
STARTUP = 7                 # samples from commanded start to first packet, as measured


class TimeSpec:
    def __init__(self, v=0.0):
        self.v = float(v)

    def get_real_secs(self):
        return self.v


class EC:
    none, overflow, timeout = "none", "overflow", "timeout"


class MD:
    error_code, has_time_spec, time_spec = EC.none, True, TimeSpec()

    def strerror(self):
        return "stub"


class Cmd:
    def __init__(self, mode):
        self.mode = mode


uhd = types.ModuleType("uhd")
uhd.types = types.SimpleNamespace(
    RXMetadata=MD, RXMetadataErrorCode=EC, TimeSpec=TimeSpec, StreamCMD=Cmd,
    TuneRequest=float,
    StreamMode=types.SimpleNamespace(start_cont=1, stop_cont=2, num_done=3))
uhd.usrp = types.SimpleNamespace(
    StreamArgs=lambda *a: types.SimpleNamespace())
sys.modules["uhd"] = uhd
import b200_coherent as rec                                    # noqa: E402


class Radio:
    PERIOD = 0.05

    def __init__(self, pps=True, split=0.0, late=0, stop_at=None):
        self.pps, self.split = pps, split
        self.late, self.stop_at = late, stop_at    # samples
        self.base = time.time()
        self.last, self.armed, self.edge = 0.0, None, self._edge()
        self.rate, self.sent, self.t0 = RATE, 0, None

    def _edge(self):
        return int(time.time() / self.PERIOD)

    def _tick(self):
        e = self._edge()
        if self.pps and e != self.edge:
            if self.armed is not None:
                self.base = (self.edge + 1) * self.PERIOD - self.armed - self.split
                self.armed = None
            self.last, self.edge = e * self.PERIOD - self.base, e

    def set_time_next_pps(self, t):
        self._tick()
        self.armed = t.v

    def get_time_last_pps(self, _):
        self._tick()
        return TimeSpec(self.last)

    def get_time_now(self, _):
        self._tick()
        return TimeSpec(time.time() - self.base)

    def get_master_clock_rate(self):
        return RATE

    def get_mboard_sensor(self, *_):
        return types.SimpleNamespace(to_bool=lambda: True)

    def set_rx_rate(self, r, _):
        self.rate = r

    def get_rx_rate(self, _):
        return self.rate

    def set_rx_freq(self, *_): pass
    set_rx_bandwidth = set_rx_antenna = set_rx_gain = set_rx_freq

    def get_rx_freq(self, _):
        return 0.0

    get_rx_gain = get_rx_freq

    def get_rx_stream(self, _):
        return self

    def issue_stream_cmd(self, cmd):
        if cmd.mode == 1:
            self.t0 = cmd.time_spec.v + (STARTUP + self.late) / self.rate

    def recv(self, buf, md, timeout):
        if self.stop_at is not None and self.sent >= self.stop_at:
            md.error_code = EC.timeout
            return 0
        md.error_code = EC.none
        md.time_spec = TimeSpec(self.t0 + self.sent / self.rate)
        n = min(buf.shape[1], 50_000)
        buf[0, :n] = 1
        self.sent += n
        return n


@contextlib.contextmanager
def radios(*batches):
    """Each open of the pair hands out the next batch."""
    it = iter(batches)
    old, old_sleep = rec.open_usrps, rec.time.sleep
    rec.open_usrps = lambda s, m, extra="": (list(next(it)), s.split(","))
    rec.time.sleep = lambda s: old_sleep(min(s, 0.075))   # 1.5 PPS periods
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            yield out
    finally:
        rec.open_usrps, rec.time.sleep = old, old_sleep


def record(out, *extra):
    sys.argv = ["b200_coherent.py", "record", "--serials", "A,B", "--mcr", "1e6",
                "--rates", "1e6,1e6", "--duration", "0.4", "--lead", "0.05",
                "--queue-depth", "2", "--out", out, *extra]
    try:
        rec.main()
        return 0
    except SystemExit as exc:
        return exc.code
    finally:
        rec.gc.enable()


class TestAlign(unittest.TestCase):
    def test_both_units_with_pps_align(self):
        with radios():
            self.assertTrue(rec.align_time([Radio(), Radio()], fatal=False))

    def test_missing_pps_is_fatal_not_aligned(self):
        for pair in ((False, False), (True, False), (False, True)):
            with self.subTest(pair), radios(), self.assertRaises(SystemExit) as e:
                rec.align_time([Radio(pps=p) for p in pair], fatal=False)
            self.assertIn("no 1PPS", str(e.exception.code))

    def test_one_tick_split_is_retried(self):
        with radios([Radio(), Radio(split=1 / RATE)], [Radio(), Radio()]) as out:
            rec.open_locked_aligned("A,B", RATE)
        self.assertIn("aligned on attempt 2", out.getvalue())


class TestRates(unittest.TestCase):
    def test_equal_whole_decimation_only(self):
        with radios():
            rec.check_decimation([56e6, 56e6], 56e6)
            for rates, mcr in (([24e6, 48e6], 48e6), ([24e6, 24e6], 56e6),
                               ([56e6, 56e6], 48e6)):
                with self.subTest(rates), self.assertRaises(SystemExit):
                    rec.check_decimation(rates, mcr)


class TestRecord(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "cap")

    def tearDown(self):
        self.tmp.cleanup()

    def run_json(self):
        with open(os.path.join(self.out, "run.json")) as fh:
            return json.load(fh)

    def test_good_capture(self):
        with radios([Radio(), Radio()]):
            self.assertEqual(record(self.out), 0)
        run = self.run_json()
        self.assertEqual(run["status"], "complete")
        self.assertEqual(run["measured_offset_ns"], 0.0)
        for leg in run["legs"]:
            self.assertEqual((leg["samples"], leg["gaps"]), (400_000, []))
            iq = np.fromfile(os.path.join(self.out, leg["file"]), dtype=np.uint32)
            self.assertEqual((len(iq), iq.min()), (400_000, 1))

    def test_leg_that_stops_early_is_not_complete(self):
        with radios([Radio(), Radio(stop_at=100_000)]):
            self.assertEqual(record(self.out), 1)
        self.assertEqual(self.run_json()["status"], "incomplete")

    def test_late_leg_is_flagged(self):
        with radios([Radio(), Radio(late=4000)]):
            self.assertEqual(record(self.out), 1)
        run = self.run_json()
        self.assertEqual(run["status"], "misaligned")
        self.assertAlmostEqual(run["measured_offset_ns"], -4e6, delta=1)

    def test_existing_capture_is_never_overwritten(self):
        os.makedirs(self.out)
        with open(os.path.join(self.out, "run.json"), "w") as fh:
            fh.write("precious")
        with radios():
            self.assertIn("REFUSING", str(record(self.out)))
        with open(os.path.join(self.out, "run.json")) as fh:
            self.assertEqual(fh.read(), "precious")

    def test_bad_caster_fails_before_the_radios_are_armed(self):
        pair = [Radio(), Radio()]
        with radios(pair):
            code = record(self.out, "--ntrip", "127.0.0.1:1:M:u:p", "--gga", "1,2")
        self.assertIn("cannot open the correction stream", str(code))
        self.assertIsNone(pair[0].t0)


if __name__ == "__main__":
    unittest.main()
