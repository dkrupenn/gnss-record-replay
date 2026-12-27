#!/usr/bin/env python3
"""
receivers.py — the receiver interface replay_corrections.py measures through.

An adapter owns the serial port and turns what its receiver speaks into
three kinds of record, yielded by read() as (kind, record):

  "epoch"       Epoch: one navigation solution
  "signals"     [Signal, ...]: one set of per-signal measurements
  "correction"  Correction: one correction message the receiver ingested
  None          anything else that parsed, which still proves it is alive

What a receiver does not report is None, never 0: a receiver that cannot
report carrier lock must not read as one that has none.

Not a CLI.
"""

import time
from collections import namedtuple

import serial

# Epoch.fix uses u-blox fixType numbering. Other receivers map onto 0, 2 and
# 3; 1, 4 and 5 are refinements only some report.
FIX = {0: "no-fix", 1: "DR", 2: "2D", 3: "3D", 4: "GNSS+DR", 5: "time"}
CARR = {0: "none", 1: "FLOAT", 2: "FIXED"}

# fix, carr   FIX and CARR codes
# num_sv      satellites used in the solution
# utc         timezone-aware datetime of the epoch
# position    (lat_deg, lon_deg, ellipsoidal height_m, hAcc_m, vAcc_m)
# itow        GPS time of week, ms
# diff_soln   1 when differential corrections were applied
# corr_age    age of the newest correction, as u-blox lastCorrectionAge
# time_ok     1 when GPS time is fully resolved
# fix_ok      0 when the receiver itself calls the fix outside its limits
Epoch = namedtuple("Epoch", "fix carr num_sv utc position itow diff_soln "
                            "corr_age time_ok fix_ok",
                   defaults=(None, None, None, None, (None,) * 5,
                             None, None, None, None, None))

# gnss, sv, sig  the receiver's own numbering
# band           1, or 2 for the second frequency
# cno            dB-Hz
# locked         carrier phase locked
# corrected      corrections applied to this signal
Signal = namedtuple("Signal", "gnss sv sig band cno locked corrected",
                    defaults=(None, None))

# used        True, False, or None when the receiver does not say
Correction = namedtuple("Correction", "used error encrypted decrypted "
                                      "protocol msg_type")


class Receiver:
    """One receiver on a serial port. Subclasses implement alive() and read()."""

    name = "?"
    carrier_lock = False        # Signal.locked is reported
    corrections = False         # Correction records and Signal.corrected are
    alive_test = "is sending data"

    def __init__(self, port, baud, **_options):
        self.port, self.baud = port, baud
        self.ser = serial.Serial(port, baud, timeout=0.3, write_timeout=2.0)

    def alive(self):
        """(responding, why)."""
        raise NotImplementedError

    def prepare(self):
        """Settings that must be in place before a reset."""

    def cold_start(self):
        """Clear stored state. False when this adapter cannot."""
        return False

    def configure(self, fmt, iface):
        """Accept corrections in fmt (None: no corrections will be sent);
        False when that cannot be done."""
        return True

    def audit(self):
        """Report the settings that gate RTK."""

    def read(self, stop_evt):
        """Yield (kind, record) until stop_evt is set."""
        raise NotImplementedError

    def probe(self):
        """(bytes, how): read the port directly, bypassing read()."""
        direct = b""
        try:
            t_probe = time.time()
            while time.time() - t_probe < 2.0 and len(direct) < 8:
                direct += self.ser.read(256)
        except Exception as exc:
            direct = f"read raised {exc}".encode()
        return direct, "direct port read"

    def drain(self, seconds):
        """Read and discard for this long. A receiver whose output nobody reads
        can stall, and what piles up would later pass for new epochs."""
        t_end = time.time() + seconds
        while time.time() < t_end:
            self.ser.read(4096)

    def write(self, data):
        self.ser.write(data)

    def quiet(self):
        """Undo whatever configure() turned on."""

    def close(self):
        self.ser.close()
