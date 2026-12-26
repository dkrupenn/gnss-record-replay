"""Synthetic end-to-end test of b200_coherent.py's pool-based rx pipeline.

Stubs the uhd module (no hardware), drives the REAL rx_receiver/rx_writer code
with a fake RX that emits a deterministic uint32 counter stream in irregular
chunk sizes, and verifies:
  1. output file is bit-exact: every sample present, in order, no dupes/loss
  2. sample/overflow accounting is correct
  3. every pool buffer is returned (no leaks, no double-returns)
  4. clean shutdown via the sentinel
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

# ---- stub uhd BEFORE importing the script (shadows any real install) ----
class _EC:
    none, overflow, timeout = 0, 1, 2

class _TS:
    def __init__(self, v=0.0):
        self.v = v
    def get_real_secs(self):
        return self.v

class _MD:
    def __init__(self):
        self.error_code = _EC.none
        self.has_time_spec = True
        self.time_spec = _TS(42.0)
    def strerror(self):
        return "stub-error"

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

# ---- fake RX: deterministic counter stream, irregular chunk sizes, one
# injected overflow event partway through ----
class FakeRX:
    def __init__(self, total):
        self.counter = 0
        self.total = total
        self.calls = 0
    def recv(self, buf, md, timeout):
        self.calls += 1
        md.error_code = _EC.none
        md.has_time_spec = True
        md.time_spec = _TS(42.0 + self.counter / 1e6)
        if self.calls == 7:                      # inject one overflow, no data
            md.error_code = _EC.overflow
            return 0
        if self.counter >= self.total:
            md.error_code = _EC.timeout
            return 0
        cap = buf.shape[1]
        want = cap if (self.calls % 3) else (cap // 2 + 7)   # irregular sizes
        n = min(want, self.total - self.counter)
        buf[0, :n] = np.arange(self.counter, self.counter + n, dtype=np.uint32)
        self.counter += n
        return n

TOTAL = 500_000
BUFSAMP = 4096
NPOOL = 6
OUT = os.path.join(os.path.dirname(__file__), "pool_test_out.bin")

rx = FakeRX(TOTAL)
q = queue.Queue()
pool = queue.Queue()
for _ in range(NPOOL):
    pool.put(np.empty((1, BUFSAMP), dtype=np.uint32))
stop = threading.Event()
result = {}

rt = threading.Thread(target=m.rx_receiver,
                      args=(rx, q, pool, TOTAL, "L1", 1e6, stop, result))
wt = threading.Thread(target=m.rx_writer,
                      args=(OUT, q, pool, np.int16, np.uint32, "L1"))
rt.start(); wt.start()
rt.join(20); wt.join(20)
assert not rt.is_alive() and not wt.is_alive(), "threads failed to finish"

data = np.fromfile(OUT, dtype=np.uint32)
assert result["L1_samples"] == TOTAL, f"sample count {result['L1_samples']} != {TOTAL}"
assert result["L1_overflows"] == 1, f"overflow count {result['L1_overflows']} != 1"
assert result["L1_first_ts"] == 42.0, "first_ts not captured"
assert len(data) == TOTAL, f"file has {len(data)} samples, expected {TOTAL}"
assert (data == np.arange(TOTAL, dtype=np.uint32)).all(), "data corrupted/reordered"

returned = 0
while not pool.empty():
    pool.get()
    returned += 1
assert returned == NPOOL, f"pool leaked buffers: {returned}/{NPOOL} returned"

os.remove(OUT)
print(f"PASS: {TOTAL:,} samples bit-exact through real rx_receiver/rx_writer "
      f"({rx.calls} recv calls, irregular chunk sizes, 1 injected overflow "
      f"counted correctly, all {NPOOL} pool buffers recycled, clean sentinel shutdown)")
