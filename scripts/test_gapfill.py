"""Verify rx_receiver/rx_writer zero-fill dropped samples and preserve the
time base -- i.e. a sample that arrives at device time T lands at file
position (T - t0) * rate, whether or not samples were lost before it.

Fake RX emits a counter stream and deliberately SKIPS a block of samples
partway through while advancing its time_spec as though real time elapsed --
exactly what an overflow looks like to UHD.
"""

import os as _os
_HERE = _os.path.dirname(_os.path.abspath(__file__))
import importlib.util
import os
import queue
import sys
import threading
import types

import numpy as np


class _EC:
    none, overflow, timeout = 0, 1, 2


class _TS:
    def __init__(self, v=0.0):
        self.v = float(v)
    def get_real_secs(self):
        return self.v


class _MD:
    def __init__(self):
        self.error_code = _EC.none
        self.has_time_spec = True
        self.time_spec = _TS(0.0)
    def strerror(self):
        return "stub"


uhd_stub = types.ModuleType("uhd")
uhd_stub.types = types.SimpleNamespace(
    RXMetadata=_MD, RXMetadataErrorCode=_EC, TimeSpec=_TS,
    TXMetadata=object, StreamCMD=object, StreamMode=object, DeviceAddr=object)
uhd_stub.usrp = types.SimpleNamespace()
sys.modules["uhd"] = uhd_stub

spec = importlib.util.spec_from_file_location(
    "b2c", _os.path.join(_HERE, "b200_coherent.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

RATE = 1_000_000.0
T0 = 5.0
TOTAL = 400_000
DROP_AT = 150_000          # emitted counter value where the gap starts
DROP_N = 37_000            # samples the "device" loses


class FakeRX:
    """Counter stream with one real gap: skips DROP_N values but advances
    time_spec across them, as a genuine overflow would."""
    def __init__(self):
        self.emitted = 0        # counter values produced (incl. skipped)
        self.dropped = False
    def recv(self, buf, md, timeout):
        md.error_code = _EC.none
        cap = buf.shape[1]
        if self.emitted >= TOTAL + DROP_N:
            md.error_code = _EC.timeout
            return 0
        if not self.dropped and self.emitted >= DROP_AT:
            self.emitted += DROP_N           # samples vanish
            self.dropped = True
            md.error_code = _EC.overflow
            return 0
        n = min(cap, 40_000)
        md.has_time_spec = True
        md.time_spec = _TS(T0 + self.emitted / RATE)
        buf[0, :n] = np.arange(self.emitted, self.emitted + n, dtype=np.uint32)
        self.emitted += n
        return n


OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gapfill_test.bin")
q, pool = queue.Queue(), queue.Queue()
for _ in range(8):
    pool.put(np.empty((1, m.CHUNK), dtype=np.uint32))
stop, result = threading.Event(), {}

rt = threading.Thread(target=m.rx_receiver,
                      args=(FakeRX(), q, pool, TOTAL, "L1", RATE, stop, result))
wt = threading.Thread(target=m.rx_writer,
                      args=(OUT, q, pool, np.int16, np.uint32, "L1"))
rt.start(); wt.start(); rt.join(30); wt.join(30)
assert not rt.is_alive() and not wt.is_alive(), "threads hung"

data = np.fromfile(OUT, dtype=np.uint32)
gaps = result["L1_gaps"]
fails = []

if len(data) != TOTAL:
    fails.append(f"file has {len(data)} samples, expected exactly {TOTAL}")
if result["L1_samples"] != TOTAL:
    fails.append(f"reported {result['L1_samples']} samples, expected {TOTAL}")
if not gaps:
    fails.append("no gap recorded")
else:
    got_n = sum(g["n_samples"] for g in gaps)
    if abs(got_n - DROP_N) > 1:
        fails.append(f"gap size {got_n}, expected ~{DROP_N}")

# the decisive check: every surviving counter value must sit at the file
# position its device timestamp implies. Counter value v was captured at
# t = T0 + v/RATE, so it belongs at index v.
nz = np.nonzero(data)[0]
mismatched = nz[data[nz] != nz.astype(np.uint32)]
if mismatched.size:
    fails.append(f"{mismatched.size} sample(s) at the wrong file position — "
                 f"time base NOT preserved (first at index {mismatched[0]})")

# index 0 legitimately holds counter value 0 -- exclude it from fill detection
zeros = np.flatnonzero(data == 0)
zeros = zeros[zeros != 0]
if zeros.size:
    lo, hi = zeros.min(), zeros.max()
    if not (DROP_AT <= lo <= DROP_AT + 40_000):
        fails.append(f"zero-fill starts at {lo}, expected within one packet of {DROP_AT}")
    if hi - lo + 1 != zeros.size:
        fails.append(f"zero-fill is not one contiguous run ({zeros.size} zeros "
                     f"spanning {lo}..{hi})")
else:
    fails.append("no zero-fill found in the file")

os.remove(OUT)
print()
print(f"  file length      : {len(data):,} samples (want {TOTAL:,})")
print(f"  gaps recorded    : {gaps}")
print(f"  zero-filled span : {zeros.min():,}..{zeros.max():,} ({zeros.size:,} samples)"
      if zeros.size else "  zero-filled span : none")
print(f"  position check   : {nz.size:,} non-zero samples, "
      f"{mismatched.size} misplaced")
print()
if fails:
    for f in fails:
        print(f"  FAIL  {f}")
    sys.exit(1)
print("PASS: gap zero-filled, file is exactly the requested length, and every "
      "surviving sample sits at the position its device timestamp implies "
      "(time base preserved).")
