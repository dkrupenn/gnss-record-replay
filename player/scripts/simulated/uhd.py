"""A stand-in for the uhd module: just enough of a B200 to test the player.

The radios share one 1PPS, consume samples in real time from a small buffer,
accept short sends, and report underflows and late starts the way UHD does.

RADIOS maps each serial to its last opened radio. FAULTS maps the last
character of a serial to faults; from another process, pass the same as JSON in SIM_FAULTS:
  late       the timed start is already past
  underflow  one underflow event after this many samples
  stall      stop accepting samples after this many
  unlock     the LO reports unlocked
"""

import collections
import json
import os
import time
import types as _types

import numpy as np

PPS = 0.05                      # seconds between edges, to keep tests quick
BUFFER_S = 0.25
MAX_ACCEPT = 77_777             # per send(), so most sends are short
FAULTS = json.loads(os.environ.get("SIM_FAULTS", "{}"))
RADIOS = {}


class TimeSpec:
    def __init__(self, v=0.0):
        self.v = float(v)

    def get_real_secs(self):
        return self.v


class _Sensor:
    def __init__(self, v):
        self.v = v

    def to_bool(self):
        return bool(self.v)

    def to_real(self):
        return float(self.v)


class TXMetadata:
    start_of_burst = end_of_burst = has_time_spec = False
    time_spec = None


class TXAsyncMetadata:
    event_code = ""


class StreamArgs:
    def __init__(self, cpu, otw):
        self.cpu_format, self.otw_format, self.channels = cpu, otw, []


class MultiUSRP:
    def __init__(self, args):
        self.args = dict(kv.split("=") for kv in args.split(","))
        self.serial = self.args["serial"]
        self.fault = FAULTS.get(self.serial[-1], {})
        self.base, self.armed = time.time(), None
        self.last, self.edge = 0.0, self._edge()
        self.rate, self.freq, self.gain = 1.0, 0.0, 0.0
        self.t0, self.played, self.wire = None, [], None
        self.sent, self.ended = 0, False
        self.events = collections.deque()
        RADIOS[self.serial] = self

    # clock
    @staticmethod
    def _edge():
        return int(time.time() / PPS)

    def _tick(self):
        e = self._edge()
        if e != self.edge:
            if self.armed is not None:
                self.base = (self.edge + 1) * PPS - self.armed
                self.armed = None
            self.last, self.edge = e * PPS - self.base, e

    def set_time_next_pps(self, t, *_):
        self._tick()
        self.armed = t.v

    def get_time_last_pps(self, *_):
        self._tick()
        return TimeSpec(self.last)

    def get_time_now(self, *_):
        self._tick()
        return TimeSpec(time.time() - self.base)

    # set-up
    def get_num_mboards(self):
        return 1

    def get_master_clock_rate(self, *_):
        return float(self.args["master_clock_rate"])

    def set_clock_source(self, *_): pass
    set_time_source = set_tx_bandwidth = set_tx_antenna = set_clock_source

    def set_tx_rate(self, r, *_): self.rate = r
    def get_tx_rate(self, *_): return self.rate
    def set_tx_freq(self, f, *_): self.freq = f
    def get_tx_freq(self, *_): return self.freq
    def set_tx_gain(self, g, *_): self.gain = g
    def get_tx_gain(self, *_): return self.gain
    def get_mboard_sensor(self, *_): return _Sensor(True)

    def get_tx_sensor(self, name, *_):
        return _Sensor(45.0 if name == "temp" else not self.fault.get("unlock"))

    def get_tx_stream(self, args):
        self.wire = args.otw_format
        return self

    # streaming
    def send(self, buf, md, timeout):
        if md.end_of_burst:
            self.ended = True
            return 0
        now = time.time() - self.base
        if md.has_time_spec:
            self.t0 = md.time_spec.v
            if self.t0 <= now or self.fault.get("late"):
                self.events.append("time_error")
        n = min(buf.shape[1], MAX_ACCEPT)
        stall = self.fault.get("stall")
        if stall is not None and self.sent >= stall:
            time.sleep(min(timeout, 0.05))
            return 0
        end = time.time() + timeout
        while self.sent + n > (max(time.time() - self.base - self.t0, 0)
                               + BUFFER_S) * self.rate:
            if time.time() > end:
                return 0
            time.sleep(0.002)
        self.played.append(np.array(buf[0, :n]))
        self.sent += n
        at = self.fault.get("underflow")
        if at is not None and self.sent >= at:
            self.fault = {**self.fault, "underflow": None}
            self.events.append("underflow")
        return n

    def recv_async_msg(self, md, timeout):
        if not self.events:
            time.sleep(min(timeout, 0.02))
            return False
        md.event_code = "tx_metadata_event_code." + self.events.popleft()
        return True


types = _types.SimpleNamespace(TimeSpec=TimeSpec, TXMetadata=TXMetadata,
                               TXAsyncMetadata=TXAsyncMetadata,
                               TuneRequest=float)
usrp = _types.SimpleNamespace(MultiUSRP=MultiUSRP, StreamArgs=StreamArgs)
