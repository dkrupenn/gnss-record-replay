"""Negative tests: does iq_check.py actually CATCH faults?

Builds deliberately broken captures and asserts the expected verdict/finding.
"""

import os as _os
_HERE = _os.path.dirname(_os.path.abspath(__file__))
import json
import os
import subprocess
import sys
import tempfile

import numpy as np

IQ_CHECK = _os.path.join(_HERE, "iq_check.py")
FS, FC = 24e6, 1578.5e6


def build(dirpath, name, iq_int16, claimed_samples=None, overflows=0):
    path = os.path.join(dirpath, name)
    iq_int16.tofile(path)
    n = len(iq_int16) // 2
    meta = {"utc_arm": "2026-08-17T00:00:00+00:00", "t0_device_s": 2.0, "mcr": 48e6,
            "fmt": "sc16", "serials": ["A", "B"], "antenna": "RX2",
            "known_offset_ns": None, "autogain": False,
            "legs": [{"leg": "L1", "file": name, "freq_hz": FC, "rate_sps": FS,
                      "gain_db": 70,
                      "samples": claimed_samples if claimed_samples else n,
                      "overflows": overflows, "first_ts": 2.0}]}
    with open(os.path.join(dirpath, "run.json"), "w") as f:
        json.dump(meta, f)
    return path


def run(dirpath):
    r = subprocess.run([sys.executable, IQ_CHECK, "--load", dirpath],
                       capture_output=True, text=True)
    return r.stdout + r.stderr, r.returncode


def noise(n, scale=1465.0, seed=1):
    rng = np.random.default_rng(seed)
    z = (rng.standard_normal(n) + 1j * rng.standard_normal(n)) / np.sqrt(2)
    iq = np.empty(n * 2, dtype=np.int16)
    iq[0::2] = np.clip(np.round(z.real * scale), -32768, 32767)
    iq[1::2] = np.clip(np.round(z.imag * scale), -32768, 32767)
    return iq


N = 3_000_000
results = []

# 1. truncated file: sidecar claims more samples than the file holds
with tempfile.TemporaryDirectory() as d:
    build(d, "trunc.sc16", noise(N), claimed_samples=N + 500_000)
    out, rc = run(d)
    ok = "sample count mismatch" in out and "VERDICT: FAIL" in out and rc == 1
    results.append(("truncated file -> FAIL", ok))

# 2. clipping: huge scale drives most samples to full scale
with tempfile.TemporaryDirectory() as d:
    build(d, "clip.sc16", noise(N, scale=40000.0))
    out, rc = run(d)
    ok = "clipping:" in out and "VERDICT: FAIL" in out and rc == 1
    results.append(("clipped capture -> FAIL", ok))

# 3. dead input: all zeros
with tempfile.TemporaryDirectory() as d:
    build(d, "dead.sc16", np.zeros(N * 2, dtype=np.int16))
    out, rc = run(d)
    ok = "all-zero" in out and "VERDICT: FAIL" in out and rc == 1
    results.append(("dead/all-zero input -> FAIL", ok))

# 4. level too low (quantisation-limited)
with tempfile.TemporaryDirectory() as d:
    build(d, "low.sc16", noise(N, scale=200.0))
    out, rc = run(d)
    ok = "very low" in out
    results.append(("very low level -> WARN", ok))

# 5. overflows reported in sidecar
with tempfile.TemporaryDirectory() as d:
    build(d, "ovf.sc16", noise(N), overflows=17)
    out, rc = run(d)
    ok = "17 overflow event(s)" in out and "DROPPED" in out
    results.append(("overflows reported -> WARN", ok))

# 6. narrowband interferer (CW jammer 3 MHz off centre)
with tempfile.TemporaryDirectory() as d:
    rng = np.random.default_rng(7)
    z = (rng.standard_normal(N) + 1j * rng.standard_normal(N)) / np.sqrt(2)
    t = np.arange(N) / FS
    z += 8.0 * np.exp(2j * np.pi * 3.0e6 * t)          # strong CW tone
    iq = np.empty(N * 2, dtype=np.int16)
    iq[0::2] = np.clip(np.round(z.real * 1000), -32768, 32767)
    iq[1::2] = np.clip(np.round(z.imag * 1000), -32768, 32767)
    build(d, "jam.sc16", iq)
    out, rc = run(d)
    ok = "NOT internal clock harmonics" in out and "1581.500 MHz" in out
    results.append(("CW interferer -> WARN", ok))

# 7. clean capture passes cleanly (no false alarms on good data)
with tempfile.TemporaryDirectory() as d:
    build(d, "clean.sc16", noise(N))
    out, rc = run(d)
    ok = "VERDICT: PASS" in out and "FAIL" not in out.split("VERDICT")[0].split("-- levels")[1]
    results.append(("clean capture -> PASS, no spurious FAILs", ok))

print()
for name, ok in results:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")
bad = [n for n, o in results if not o]
print()
if bad:
    print(f"{len(bad)} fault-detection test(s) FAILED: {bad}")
    sys.exit(1)
print(f"all {len(results)} fault-detection tests passed")
