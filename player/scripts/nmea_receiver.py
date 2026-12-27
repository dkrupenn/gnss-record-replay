#!/usr/bin/env python3
"""
nmea_receiver.py — the NMEA adapter: any receiver that sends NMEA 0183
4.10/4.11 on a serial port.

  GGA      RTK state from the fix quality: 4 = FIXED, 5 = FLOAT, else none
  GSA      satellites used, and 2D or 3D
  GSV      C/N0 per signal, banded by the 4.11 signal ID where present
  RMC/ZDA  the date GGA lacks, for UTC

NMEA reports neither carrier lock nor which corrections were used, and has
no control: cold start and the correction input are set up on the receiver
itself. GSA and GSV are applied at the next GGA, so on a receiver that sends
them after GGA, satellites used and C/N0 lag the RTK state by one epoch.

Not a CLI.
"""

import time
from datetime import date, datetime, timedelta, timezone

from receivers import Epoch, Receiver, Signal

# GGA fix quality -> CARR code; every other quality is no RTK.
RTK = {4: 2, 5: 1}
# GGA fix quality -> FIX code where it is not a GNSS fix: invalid, dead
# reckoning, manual input, simulator.
NOT_GNSS = {0: 0, 6: 1, 7: 0, 8: 0}
# GGA fix qualities that mean differential corrections were applied.
DIFFERENTIAL = {2, 4, 5}

# NMEA 4.11 system ID by talker. GN, the combined talker, carries the system
# in GSA's last field instead.
SYSTEMS = {"GP": 1, "GL": 2, "GA": 3, "GB": 4, "BD": 4, "GQ": 5, "QZ": 5,
           "GI": 6}
# NMEA 4.11 signal IDs outside the L1 band, by system ID. An ID not listed
# counts as band 1, so one this table does not know cannot make a
# single-frequency receiver look dual-frequency.
NMEA_BAND2_SIGIDS = {
    1: {4, 5, 6, 7, 8},                 # GPS L2 P(Y), L2C-M/L, L5-I/Q
    2: {3, 4},                          # GLONASS G2 C/A, G2 P
    3: {1, 2, 3, 4, 5},                 # Galileo E5a, E5b, E5a+b, E6
    4: {5, 6, 7, 8, 9, 10, 11, 12},     # BeiDou B2a, B2b, B3, B2I, B2Q
    5: {5, 6, 7, 8, 9, 10},             # QZSS L2C, L5, L6
    6: {1, 2, 3, 4},                    # NavIC L5, S
}

GPS_EPOCH = datetime(1980, 1, 6, tzinfo=timezone.utc)
GPS_UTC_LEAP_S = 18                     # since 2017-01-01
WEEK_MS = 7 * 86400 * 1000
# Upper bounds, in s, of u-blox's lastCorrectionAge buckets 1..11; 12 beyond.
AGE_BUCKETS = (1, 2, 5, 10, 15, 20, 30, 45, 60, 90, 120)


def sentence(line):
    """(talker, type, fields) of one NMEA line; None if it is not NMEA,
    False if its checksum is missing or wrong."""
    if isinstance(line, bytes):
        line = line.decode("ascii", "replace")
    i = line.rfind("$")
    if i < 0:
        return None
    body, star, cs = line[i + 1:].strip().partition("*")
    if len(body) < 5:
        return None
    try:
        want = int(cs[:2], 16) if star and len(cs) >= 2 else None
    except ValueError:
        want = None
    got = 0
    for ch in body:
        got ^= ord(ch)
    if want != got:
        return False
    fields = body.split(",")
    return fields[0][:2], fields[0][2:], fields[1:]


def _int(s, base=10):
    try:
        return int(s, base)
    except (TypeError, ValueError):
        return None


def _float(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _field(f, i):
    return f[i] if i < len(f) else ""


def _tod(s):
    """Seconds of day from hhmmss[.ss]."""
    if len(s) < 6:
        return None
    h, m, sec = _int(s[0:2]), _int(s[2:4]), _float(s[4:])
    if None in (h, m, sec):
        return None
    return h * 3600 + m * 60 + sec


def _degrees(v, hemi):
    """Signed degrees from (d)ddmm.mmmm and N/S/E/W."""
    dot = v.find(".")
    if dot < 0:
        dot = len(v)
    deg, mins = _int(v[:dot - 2]), _float(v[dot - 2:])
    if deg is None or mins is None:
        return None
    d = deg + mins / 60.0
    return round(-d if hemi in ("S", "W") else d, 9)


def age_bucket(seconds):
    """Correction age in s as u-blox lastCorrectionAge (0 = none)."""
    if seconds is None:
        return 0
    for i, hi in enumerate(AGE_BUCKETS, 1):
        if seconds < hi:
            return i
    return len(AGE_BUCKETS) + 1


class NmeaParser:
    """NMEA lines in, receiver records out. No I/O."""

    def __init__(self):
        self.sentences = 0
        self.bad_checksums = 0
        self.date = None        # (date, seconds of day it was stamped at)
        self.gsa = []           # (navMode, {(system, sv)}) since the last GGA
        self.used = None        # satellites used, from the last GSA set
        self.nav_mode = None    # GSA 1 none, 2 2D, 3 3D
        self.sigs = {}          # (system, sv, sig) -> Signal since the last GGA

    def feed(self, line):
        """One line. Returns [(kind, record), ...] as Receiver.read yields."""
        s = sentence(line)
        if s is None:
            return []
        if s is False:
            self.bad_checksums += 1
            return []
        self.sentences += 1
        talker, kind, f = s
        if kind == "GGA":
            out = [("signals", list(self.sigs.values()))] if self.sigs else []
            self.sigs = {}
            return out + [("epoch", self._gga(f))]
        if kind == "GSA":
            self._gsa(talker, f)
        elif kind == "GSV":
            self._gsv(talker, f)
        elif kind == "RMC":
            d = _field(f, 8)
            self._stamp(_int(d[4:6]), _int(d[2:4]), _int(d[0:2]),
                        _tod(_field(f, 0)), century=2000)
        elif kind == "ZDA":
            self._stamp(_int(_field(f, 3)), _int(_field(f, 2)),
                        _int(_field(f, 1)), _tod(_field(f, 0)))
        return [(None, None)]

    def _stamp(self, y, m, d, tod, century=0):
        if None in (y, m, d, tod):
            return
        try:
            self.date = (date(century + y, m, d), tod)
        except ValueError:
            pass

    def _utc(self, tod):
        if self.date is None or tod is None:
            return None
        d, at = self.date
        # The date can come from the other side of midnight than this GGA.
        if tod < at - 43200:
            d += timedelta(days=1)
        elif tod > at + 43200:
            d -= timedelta(days=1)
        return (datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
                + timedelta(seconds=tod))

    def _gsa(self, talker, f):
        system = _int(_field(f, 17), 16) or SYSTEMS.get(talker, 0)
        svs = {(system, sv) for sv in (_int(x) for x in f[2:14]) if sv}
        self.gsa.append((_int(_field(f, 1)), svs))

    def _gsv(self, talker, f):
        system = SYSTEMS.get(talker, 0)
        rest = f[3:]
        sig = 0
        if len(rest) % 4 == 1:
            sig = _int(rest.pop(), 16) or 0
        band = 2 if sig in NMEA_BAND2_SIGIDS.get(system, ()) else 1
        for k in range(0, len(rest) - 3, 4):
            sv = _int(rest[k])
            if sv is not None:
                self.sigs[(system, sv, sig)] = Signal(
                    system, sv, sig, band, _int(rest[k + 3]))

    def _gga(self, f):
        if self.gsa:
            modes = [m for m, _ in self.gsa if m]
            self.nav_mode = max(modes) if modes else None
            self.used = set().union(*(svs for _, svs in self.gsa))
            self.gsa = []
        q = _int(_field(f, 5))
        if q is None:
            fix = None
        elif q in NOT_GNSS:
            fix = NOT_GNSS[q]
        else:
            fix = 2 if self.nav_mode == 2 else 3
        position = (None,) * 5
        if fix is not None and fix >= 2:
            lat = _degrees(_field(f, 1), _field(f, 2))
            lon = _degrees(_field(f, 3), _field(f, 4))
            alt, sep = _float(_field(f, 8)), _float(_field(f, 10))
            if lat is not None and lon is not None:
                h = None if alt is None or sep is None else round(alt + sep, 4)
                position = (lat, lon, h, None, None)
        utc = self._utc(_tod(_field(f, 0)))
        itow = None
        if utc is not None:
            gps_ms = round(((utc - GPS_EPOCH).total_seconds()
                            + GPS_UTC_LEAP_S) * 1000)
            itow = gps_ms % WEEK_MS
        return Epoch(fix=fix, carr=None if q is None else RTK.get(q, 0),
                     num_sv=(len(self.used) if self.used is not None
                             else _int(_field(f, 6))),
                     utc=utc, position=position, itow=itow,
                     diff_soln=None if q is None else int(q in DIFFERENTIAL),
                     corr_age=age_bucket(_float(_field(f, 12))))


class NmeaReceiver(Receiver):
    """Any receiver that sends NMEA 4.10/4.11. Watched, never controlled."""

    name = "nmea"
    alive_test = "is sending NMEA"

    def __init__(self, port, baud, **_options):
        super().__init__(port, baud)
        self.parser = NmeaParser()

    def alive(self, timeout=3.0):
        try:
            self.ser.reset_input_buffer()
        except Exception as exc:
            return False, f"cannot use the port: {exc}"
        buf, got = b"", 0
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                data = self.ser.read(256)
            except Exception as exc:
                return False, str(exc)
            got += len(data)
            *lines, buf = (buf + data).split(b"\n")
            for line in lines:
                s = sentence(line)
                if s:
                    return True, f"{s[0]}{s[1]} after {got} bytes"
        if got:
            return False, (f"{got} bytes but no valid NMEA sentence — wrong "
                           f"--baud, or NMEA output is off")
        return False, f"nothing received in {timeout:.0f} s"

    def cold_start(self):
        print("[rst ] cold start is manual with --receiver nmea: cold-start the "
              "receiver with its own")
        print("[rst ] tool before the run, or time to FIXED is from a warm "
              "start")
        return False

    def configure(self, fmt, iface):
        print("[cfg ] configuration is manual with --receiver nmea: the "
              "receiver must send GGA, GSA")
        print("[cfg ] and GSV, with RMC or ZDA for the date"
              + (f", and accept {fmt} on this port" if fmt else ""))
        if fmt == "SPARTN":
            print("[cfg ] in practice only u-blox receivers accept SPARTN; "
                  "others need an RTCM capture")
        return True

    def read(self, stop_evt):
        buf = b""
        while not stop_evt.is_set():
            try:
                data = self.ser.read(4096)
            except Exception:
                time.sleep(0.1)
                continue
            if not data:
                continue
            *lines, buf = (buf + data).split(b"\n")
            if len(buf) > 4096:
                buf = b""
            for line in lines:
                yield from self.parser.feed(line)

    def close(self):
        p = self.parser
        if p.bad_checksums:
            print(f"[nmea] {p.bad_checksums} of {p.sentences + p.bad_checksums}"
                  f" sentences failed their checksum: is another program "
                  f"reading {self.port}?")
        super().close()
