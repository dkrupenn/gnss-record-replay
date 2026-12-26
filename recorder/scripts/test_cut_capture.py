#!/usr/bin/env python3
"""test_cut_capture.py — cut_capture.py keeps both legs aligned and its
run.json truthful. No hardware: builds a small counter-valued capture."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
RATE = 1000.0            # samples per second, tiny on purpose
SECONDS = 20


def make_capture(d):
    n = int(RATE * SECONDS)
    legs = []
    for leg, freq in (("L1", 1584.5e6), ("L2", 1223e6)):
        name = f"{leg}_{freq/1e6:.1f}MHz_test.sc16"
        iq = np.zeros((n, 2), dtype=np.int16)
        iq[:, 0] = np.arange(n) % 30000          # I = sample index, so offsets are checkable
        iq[:, 1] = -(np.arange(n) % 30000)
        iq.tofile(os.path.join(d, name))
        legs.append({"leg": leg, "file": name, "freq_hz": freq, "rate_sps": RATE,
                     "gain_db": 40.0, "samples": n, "overflows": 0,
                     "gaps": [{"at_sample": 5500, "n_samples": 1000}],
                     "gap_samples": 1000, "first_ts": 3.0})
    run = {"status": "complete", "utc_arm": "2026-08-23T01:15:24+00:00",
           "t0_device_s": 3.0, "fmt": "sc16", "serials": ["1111", "2222"],
           "duration_s": SECONDS, "utc_rf_start": "2026-08-23T01:15:26+00:00",
           "legs": legs,
           "corrections": {"started_utc": "2026-08-23T01:15:25+00:00",
                           "mount": "TEST", "gga_source": "static 0,0", "chunks": 20}}
    with open(os.path.join(d, "run.json"), "w") as fh:
        json.dump(run, fh)
    with open(os.path.join(d, "corrections.jsonl"), "w") as fh:
        fh.write(json.dumps({"_header": "cmfix correction log v2",
                             "started_utc": run["corrections"]["started_utc"]}) + "\n")
        for t in range(20):
            fh.write(json.dumps({"t": t + 0.5, "d": "AA=="}) + "\n")


def load(path):
    with open(path) as fh:
        return json.load(fh)


def cut(src, dst, *extra):
    return subprocess.run([sys.executable, os.path.join(HERE, "cut_capture.py"),
                           "--load", src, "--out", dst, "--start", "5",
                           "--duration", "2", *extra],
                          capture_output=True, text=True)


class TestCut(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = os.path.join(self.tmp.name, "src")
        os.makedirs(self.src)
        make_capture(self.src)

    def tearDown(self):
        self.tmp.cleanup()

    def test_sc16_cut_is_aligned_and_redacted(self):
        dst = os.path.join(self.tmp.name, "out")
        r = cut(self.src, dst)
        self.assertEqual(r.returncode, 0, r.stderr)
        run = load(os.path.join(dst, "run.json"))
        self.assertEqual(run["serials"], ["redacted", "redacted"])
        self.assertNotIn("corrections", run)
        self.assertFalse(os.path.exists(os.path.join(dst, "corrections.jsonl")))
        self.assertEqual(run["utc_rf_start"], "2026-08-23T01:15:31+00:00")
        self.assertAlmostEqual(run["t0_device_s"], 8.0)
        for leg in run["legs"]:
            self.assertEqual(leg["samples"], 2000)
            self.assertEqual(leg["gaps"], [{"at_sample": 500, "n_samples": 1000}])
            iq = np.fromfile(os.path.join(dst, leg["file"]), dtype=np.int16).reshape(-1, 2)
            self.assertEqual(len(iq), 2000)
            self.assertEqual(int(iq[0, 0]), 5000)   # first sample is index 5 s x 1000
            self.assertEqual(int(iq[-1, 0]), 6999)

    def test_sc8_conversion_keeps_top_bits(self):
        dst = os.path.join(self.tmp.name, "out8")
        r = cut(self.src, dst, "--fmt", "sc8")
        self.assertEqual(r.returncode, 0, r.stderr)
        run = load(os.path.join(dst, "run.json"))
        self.assertEqual(run["fmt"], "sc8")
        leg = run["legs"][0]
        self.assertTrue(leg["file"].endswith(".sc8"))
        iq = np.fromfile(os.path.join(dst, leg["file"]), dtype=np.int8).reshape(-1, 2)
        self.assertEqual(int(iq[0, 0]), (5000 + 128) >> 8)
        self.assertEqual(int(iq[0, 1]), (-5000 + 128) >> 8)

    def test_corrections_window(self):
        dst = os.path.join(self.tmp.name, "outc")
        r = cut(self.src, dst, "--with-corrections")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(dst, "corrections.jsonl")) as fh:
            lines = [json.loads(l) for l in fh]
        # corrections started 1 s before RF, so RF 5..7 s is correction time 6..8 s
        self.assertEqual([round(l["t"], 4) for l in lines[1:]], [0.5, 1.5])
        self.assertEqual(lines[0]["started_utc"], "2026-08-23T01:15:31+00:00")

    def test_fragment_passes_iq_check(self):
        """End to end: record-shaped capture -> sc8 cut -> iq_check --load."""
        path = os.path.join(self.src, "run.json")
        run = load(path)
        for leg in run["legs"]:                # realistic levels and rate
            n = 600_000
            iq = (np.random.default_rng(1).standard_normal(2 * n) * 1000).astype(np.int16)
            iq.tofile(os.path.join(self.src, leg["file"]))
            leg.update(rate_sps=56e6, samples=n, gaps=[], gap_samples=0, overflows=17)
        with open(path, "w") as fh:
            json.dump(run, fh)
        dst = os.path.join(self.tmp.name, "frag")
        r = subprocess.run([sys.executable, os.path.join(HERE, "cut_capture.py"),
                            "--load", self.src, "--out", dst, "--start", "0.001",
                            "--duration", "0.008", "--fmt", "sc8"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run([sys.executable, os.path.join(HERE, "iq_check.py"),
                            "--load", dst], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("overflow event", r.stdout)

    def test_window_past_end_is_refused(self):
        dst = os.path.join(self.tmp.name, "bad")
        r = subprocess.run([sys.executable, os.path.join(HERE, "cut_capture.py"),
                            "--load", self.src, "--out", dst, "--start", "19",
                            "--duration", "5"], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(os.path.exists(dst))


if __name__ == "__main__":
    unittest.main()
