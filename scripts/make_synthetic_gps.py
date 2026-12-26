#!/usr/bin/env python3
"""Generate a synthetic L1 capture with known GPS satellites buried in noise,
so iq_check.py's acquisition engine can be validated against ground truth.

Writes interleaved int16 (sc16) exactly like b200_coherent.py does.
"""

import os as _os
_HERE = _os.path.dirname(_os.path.abspath(__file__))
import argparse
import json
import os
import sys

import numpy as np

sys.path.insert(0, _HERE)
from iq_check import ca_code, CA_CHIP_RATE, GPS_L1_HZ   # reuse the real generator

# A CLI, because this writes tens of megabytes: running it bare -- or probing it
# with --help -- used to dump a 48 MB capture into whatever directory you were
# standing in, with no way to redirect it.
_ap = argparse.ArgumentParser(
    description=__doc__,
    formatter_class=argparse.RawDescriptionHelpFormatter)
_ap.add_argument("--out", default=None, metavar="DIR",
                 help="directory to write the capture and run.json into "
                      "(default: a temporary directory, so nothing is "
                      "clobbered by accident)")
_ap.add_argument("--duration", type=float, default=0.5, metavar="SECONDS",
                 help="capture length (default 0.5 s = 48 MB at 24 Msps)")
_ap.add_argument("--seed", type=int, default=12345,
                 help="RNG seed; the same seed gives byte-identical output")
_a = _ap.parse_args()

OUT_DIR = _a.out or __import__("tempfile").mkdtemp(prefix="synthgps-")
os.makedirs(OUT_DIR, exist_ok=True)
FS = 24e6
FC = 1578.5e6
DUR = _a.duration
SCALE = 1465.0          # puts the noise floor near -30 dBFS per component

# ground truth: (prn, doppler_hz, code_phase_chips, C/N0 dB-Hz)
SATS = [(5, 1500.0, 100.0, 47.0),
        (12, -2500.0, 511.0, 45.0),
        (20, 3500.0, 800.0, 43.0)]

f_nom = GPS_L1_HZ - FC
n_total = int(DUR * FS)
codes = {p: ca_code(p) for p, _, _, _ in SATS}
amps = {}
for p, dop, ph, cn0 in SATS:
    # C/N0 = 10log10(A^2 * fs) with unit-variance complex noise
    amps[p] = float(np.sqrt(10 ** (cn0 / 10.0) / FS))

path = os.path.join(OUT_DIR, "synth_L1_1578.5MHz_24Msps.sc16")
rng = np.random.default_rng(_a.seed)
BLK = 1 << 20
written = 0
with open(path, "wb") as f:
    while written < n_total:
        n = min(BLK, n_total - written)
        idx = np.arange(written, written + n, dtype=np.float64)
        t = idx / FS
        z = (rng.standard_normal(n) + 1j * rng.standard_normal(n)) / np.sqrt(2.0)
        for p, dop, ph, cn0 in SATS:
            chip = (np.floor(t * CA_CHIP_RATE + ph).astype(np.int64)) % 1023
            z += amps[p] * codes[p][chip] * np.exp(2j * np.pi * (f_nom + dop) * t)
        iq = np.empty(n * 2, dtype=np.int16)
        iq[0::2] = np.clip(np.round(z.real * SCALE), -32768, 32767)
        iq[1::2] = np.clip(np.round(z.imag * SCALE), -32768, 32767)
        iq.tofile(f)
        written += n

meta = {
    "utc_arm": "2026-08-17T00:00:00+00:00", "t0_device_s": 2.0, "mcr": 48e6,
    "fmt": "sc16", "serials": ["SYNTH1", "SYNTH2"], "antenna": "RX2",
    "autogain": False,
    "legs": [{"leg": "L1", "file": os.path.basename(path), "freq_hz": FC,
              "rate_sps": FS, "gain_db": 70, "samples": n_total, "overflows": 0,
              "first_ts": 2.0}],
}
with open(os.path.join(OUT_DIR, "run.json"), "w") as f:
    json.dump(meta, f, indent=2)

print(f"wrote {path} ({os.path.getsize(path)/1e6:.1f} MB, {n_total:,} samples)")
print("ground truth:")
for p, dop, ph, cn0 in SATS:
    print(f"  PRN {p:2d}  Doppler {dop:+7.0f} Hz  phase {ph:6.1f} chips  C/N0 {cn0} dB-Hz")
