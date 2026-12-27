#!/usr/bin/env python3
"""test_tools.py — the capture tools must not pass a broken capture."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import chain_check                                             # noqa: E402

N = 400_000
NOISE = (np.random.default_rng(0).standard_normal(2 * N) * 1000).astype(np.int16).tobytes()


def tool(name, *args):
    p = subprocess.run([sys.executable, os.path.join(HERE, name), *args],
                       capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


class TestIqCheck(unittest.TestCase):
    def verdict(self, raw=NOISE, leg=None, **meta):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "a.sc16"), "wb") as fh:
                fh.write(raw)
            entry = {"leg": "L1", "file": "a.sc16", "freq_hz": 1584.5e6,
                     "rate_sps": 56e6, "samples": len(raw) // 4, "overflows": 0,
                     "gaps": [], **(leg or {})}
            with open(os.path.join(d, "run.json"), "w") as fh:
                json.dump({"fmt": "sc16", "mcr": 56e6, "legs": [entry], **meta}, fh)
            rc, out = tool("iq_check.py", "--load", d)
            self.assertNotIn("Traceback", out)
            return rc, out

    def test_good(self):
        rc, out = self.verdict(status="complete", duration_s=N / 56e6)
        self.assertEqual(rc, 0, out)

    def test_broken_captures_fail(self):
        for name, kw in {
            "short": dict(status="complete", duration_s=600),
            "recorder died": dict(status="streaming"),
            "recorder said so": dict(status="incomplete"),
            "legs offset": dict(status="complete", measured_offset_ns=479.0),
            "empty file": dict(raw=b""),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.verdict(**kw)[0], 1)

    def test_partial_sample_and_gap_without_overflow_warn(self):
        self.assertIn("mid-sample", self.verdict(raw=NOISE + b"x",
                                                 leg={"samples": N})[1])
        gap = {"gaps": [{"at_sample": 5, "n_samples": 9000}], "gap_samples": 9000}
        out = self.verdict(leg=gap)[1]
        self.assertIn("ZERO-FILLED", out)


class TestAcquisition(unittest.TestCase):
    def test_finds_exactly_the_synthetic_satellites(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(tool("make_synthetic_gps.py", "--out", d,
                                  "--duration", "0.06")[0], 0)
            _, out = tool("iq_check.py", "--load", d, "--acquire",
                          "--prns", "1,5,12,17,20,30")
        prns = [int(line.split("PRN")[1][:3]) for line in out.splitlines()
                if "PRN " in line and "C/N0" in line]
        self.assertEqual(sorted(prns), [5, 12, 20], out)


class TestToSc8(unittest.TestCase):
    def test_converts_whole_samples_and_leaves_no_partial(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "a.sc16")
            with open(src, "wb") as fh:
                fh.write(NOISE + b"xyz")
            new = os.path.join(d, "new", "dir")
            rc, out = tool("to_sc8.py", src, "--outdir", new)
            self.assertEqual((rc, os.listdir(new)), (0, ["a.sc8"]), out)
            rc, out = tool("to_sc8.py", src)
            self.assertEqual(rc, 0, out)
            self.assertEqual(sorted(os.listdir(d)),
                             ["a.sc16", "a.sc8", "new"])
            got = np.fromfile(os.path.join(d, "a.sc8"), dtype=np.int8)
            want = (np.frombuffer(NOISE, np.int16).astype(int) + 128) >> 8
            np.testing.assert_array_equal(got, want)


class TestChainCheck(unittest.TestCase):
    def layer3(self, meta, serials=("A", "B")):
        def fake_run(cmd, **_):
            out = cmd[cmd.index("--out") + 1]
            os.makedirs(out)
            with open(os.path.join(out, "run.json"), "w") as fh:
                json.dump(meta, fh)
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        real, py = chain_check.subprocess, chain_check.UHD_PYTHON
        chain_check.subprocess = types.SimpleNamespace(run=fake_run)
        chain_check.UHD_PYTHON = sys.executable
        try:
            with tempfile.TemporaryDirectory() as d, \
                 contextlib.redirect_stdout(io.StringIO()):
                a = types.SimpleNamespace(volume=d, rate=56e6, freqs="1,2", duration=30)
                rep = chain_check.Report()
                chain_check.layer_full(a, rep, list(serials))
                return rep.ok(3)
        finally:
            chain_check.subprocess, chain_check.UHD_PYTHON = real, py

    def test_layer_3_needs_a_complete_clean_capture(self):
        leg = {"leg": "L1", "samples": 9, "overflows": 0, "gap_samples": 0}
        self.assertTrue(self.layer3({"status": "complete", "legs": [leg]}))
        self.assertFalse(self.layer3({"status": "streaming", "legs": [{"leg": "L1"}]}))
        self.assertFalse(self.layer3({"status": "incomplete", "legs": [leg]}))
        self.assertFalse(self.layer3({"status": "complete",
                                      "legs": [{**leg, "gap_samples": 5}]}))
        self.assertFalse(self.layer3({"status": "complete", "legs": [leg]}, ["A"]))

    def test_a_radio_that_stops_early_fails_layer_2(self):
        res = {"received": 1000, "dropped": 0, "overruns": 0, "seq_rx": 0, "timeout_rx": 0}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(chain_check.judge(chain_check.Report(), "x", "A", res, 56e6, 30))
            res["received"] = int(56e6 * 30)
            self.assertTrue(chain_check.judge(chain_check.Report(), "x", "A", res, 56e6, 30))

    def test_the_second_radio_opens_only_once_the_first_streams(self):
        fake = ("import sys, time\n"
                "print(time.time(), flush=True); time.sleep(0.3)\n"
                "print('Testing receive rate', flush=True); time.sleep(0.5)\n"
                "print('Num received samples:     7', time.time())\n")
        real, secs = chain_check.benchmark_cmd, []
        chain_check.benchmark_cmd = lambda s, rate, d, ref: (
            secs.append(d) or [sys.executable, "-c", fake])
        try:
            res = chain_check.run_benchmarks(["A", "B"], 56e6, 30, "internal")
        finally:
            chain_check.benchmark_cmd = real
        opened = [float(res[s]["_raw"][0]) for s in "AB"]
        self.assertGreater(opened[1] - opened[0], 0.29)
        self.assertLess(opened[1], float(res["A"]["_raw"][-1].split()[-1]))
        self.assertEqual([res[s]["received"] for s in "AB"], [7, 7])
        self.assertEqual(secs, [30 + chain_check.OPEN_S, 30])

    def test_a_radio_that_never_opened_is_not_a_bandwidth_problem(self):
        rep, out = chain_check.Report(), io.StringIO()
        full = {"received": int(56e6 * 30), "dropped": 0, "overruns": 0,
                "seq_rx": 0, "timeout_rx": 0}
        with contextlib.redirect_stdout(out):
            chain_check.judge(rep, "unit A alone", "A", full, 56e6, 30)
            chain_check.judge(rep, "unit A with both running", "A",
                              {"_raw": ["claim_interface"]}, 56e6, 30)
            chain_check.diagnose(rep, 448e6)
        self.assertIn("nothing about the rate", out.getvalue())
        self.assertNotIn("sharing USB bandwidth", out.getvalue())


if __name__ == "__main__":
    unittest.main()
