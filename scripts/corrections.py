#!/usr/bin/env python3
"""
corrections.py — shared GNSS correction plumbing for the record-replay rig.

Imported by b200_coherent.py, which records corrections alongside the RF, in one
process, on one drive. pyserial is imported only when a serial GGA source is
used, so nothing else here needs more than the standard library.

What lives here
---------------
  sniff_correction_format()  tell RTCM3 from SPARTN by decoding the framing
  GGA sources               static | live serial NMEA | OctoClock-G GPSDO
  NtripClient               minimal NTRIP v1/v2 client with periodic GGA
  record_corrections()      timestamped JSONL capture, format auto-detected

Why dynamic GGA matters (and why it is not optional for a drive)
---------------------------------------------------------------
PointPerfect localized mountpoints pick what they send you from the NMEA GGA
the client pushes upstream. For NEAR-RTCM this is a VRS: the caster synthesises
a reference station AT THE POSITION YOU REPORT. A fixed GGA therefore leaves
the virtual base parked at the start point while the vehicle drives away, and
observation-space RTK degrades with baseline (ionospheric decorrelation — you
generally want to stay inside ~10-35 km). For NEAR-SPARTN (state-space) a stale
GGA is less punishing but still selects the wrong region eventually. So on a
moving capture the GGA must track the vehicle.

No keys anywhere in here, deliberately: verified on real captures (2026-08)
that PointPerfect's NTRIP delivery is plaintext — every SPARTN frame came back
with the Encryption-and-Authentication Flag clear, and RTCM3 is never
encrypted. Dynamic keys belong to the MQTT / L-band path only.
"""

import base64
import json
import os
import socket
import threading
import time
from datetime import datetime, timezone


# ── format identification ────────────────────────────────────────────────────
def _crc24q(data):
    crc = 0
    for byte in data:
        crc ^= byte << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1864CFB
    return crc & 0xFFFFFF


def sniff_correction_format(buf):
    """Identify a correction byte stream as 'RTCM3', 'SPARTN', or None.

    RTCM3  0xD3 preamble, 10-bit length, CRC-24Q trailer. The CRC is checked,
           not just the preamble: a preamble+plausible-length test alone
           "finds" frames in random data (confirmed while testing this).
    SPARTN 0x73 preamble, 7-bit type, 10-bit payload length. Validated by
           requiring frames to chain head-to-tail — one plausible header
           proves nothing, a run of them does.
    """
    def rtcm_score(b):
        n = i = 0
        while i < len(b) - 6:
            if b[i] == 0xD3 and (b[i + 1] & 0xFC) == 0:
                ln = ((b[i + 1] & 0x03) << 8) | b[i + 2]
                end = i + 3 + ln
                if 0 < ln < 1024 and end + 3 <= len(b):
                    want = (b[end] << 16) | (b[end + 1] << 8) | b[end + 2]
                    if _crc24q(b[i:end]) == want:
                        n += 1
                        i = end + 3
                        continue
            i += 1
        return n

    def spartn_score(b):
        best = 0
        for start in range(min(len(b), 512)):
            if b[start] != 0x73:
                continue
            n, i = 0, start
            while i < len(b) - 6:
                if b[i] != 0x73:
                    break
                mt = b[i + 1] >> 1
                paylen = ((b[i + 1] & 0x01) << 9) | (b[i + 2] << 1) | (b[i + 3] >> 7)
                eaf = (b[i + 3] >> 6) & 0x01
                crclen = {0: 1, 1: 2, 2: 3, 3: 4}[(b[i + 3] >> 4) & 0x03]
                if mt not in (0, 1, 2, 3, 4, 120) or not 0 < paylen < 1024:
                    break
                hdr = 4 if ((b[i + 4] >> 3) & 0x01) == 0 else 6
                if eaf:
                    hdr += 2
                nxt = i + 4 + hdr + paylen + crclen
                if nxt > len(b):
                    n += 1
                    break
                n += 1
                i = nxt
            best = max(best, n)
            if best >= 4:
                break
        return best

    r, s = rtcm_score(buf), spartn_score(buf)
    if r >= 2 and r >= s:
        return "RTCM3"
    if s >= 3:
        return "SPARTN"
    return None


# ── NMEA GGA ─────────────────────────────────────────────────────────────────
def parse_latlon(s):
    """'LAT,LON[,ALT]' -> (lat, lon, alt)."""
    if not s:
        return None
    v = [float(x) for x in s.split(",")]
    if len(v) == 2:
        v.append(0.0)
    if len(v) != 3:
        raise ValueError("expected LAT,LON or LAT,LON,ALT")
    if abs(v[0]) > 90 or abs(v[1]) > 180:
        raise ValueError(f"latitude/longitude out of range: {s}")
    return tuple(v)


def nmea_gga(lat, lon, alt=0.0):
    """Build a $GPGGA sentence with a valid checksum."""
    t = time.gmtime()
    hhmmss = f"{t.tm_hour:02d}{t.tm_min:02d}{t.tm_sec:02d}.00"
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"

    def dm(deg, width):
        # Round first, split second: formatting the minutes on their own turns
        # 36.99999999 into 36 deg 60.0000 min, which is not a valid position.
        d, m = divmod(round(abs(deg) * 600000), 600000)
        return f"{d:0{width}d}{m / 10000:07.4f}"

    lat_s, lon_s = dm(lat, 2), dm(lon, 3)
    body = (f"GPGGA,{hhmmss},{lat_s},{ns},{lon_s},{ew},1,12,1.0,"
            f"{alt:.1f},M,0.0,M,,")
    ck = 0
    for ch in body:
        ck ^= ord(ch)
    return f"${body}*{ck:02X}\r\n".encode()


def _nmea_ok(sentence):
    """Validate an NMEA sentence's XOR checksum."""
    s = sentence.strip()
    if not s.startswith("$") or "*" not in s:
        return False
    body, _, ck = s[1:].partition("*")
    try:
        want = int(ck[:2], 16)
    except ValueError:
        return False
    got = 0
    for ch in body:
        got ^= ord(ch)
    return got == want


class StaticGga:
    """Fixed position. Correct for a stationary bench capture; WRONG for a
    drive — see the module docstring."""

    def __init__(self, lat, lon, alt=0.0):
        self.pos = (lat, lon, alt)
        self.kind = f"static {lat:.5f},{lon:.5f}"

    def get(self):
        return nmea_gga(*self.pos)

    def close(self):
        pass


class SerialGga:
    """Live position from any NMEA receiver on a serial port.

    Forwards the receiver's own GGA verbatim (already correctly formatted and
    checksummed) rather than re-deriving it. Falls back to the last good
    sentence if the receiver briefly stops producing one.
    """

    def __init__(self, port, baud=38400, max_age=15.0):
        import serial                       # imported lazily: RF-only runs don't need it
        self.ser = serial.Serial(port, baud, timeout=0.5)
        self.kind = f"serial {port}@{baud}"
        self.max_age = max_age
        self._last = None
        self._last_t = 0.0
        self._stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        buf = b""
        while not self._stop.is_set():
            try:
                buf += self.ser.read(256)
            except Exception:
                time.sleep(0.5)
                continue
            while b"\n" in buf:
                line, _, buf = buf.partition(b"\n")
                s = line.decode("ascii", "ignore").strip()
                # any talker ID: GPGGA, GNGGA, GLGGA ...
                if len(s) > 6 and s[0] == "$" and s[3:6] == "GGA" and _nmea_ok(s):
                    self._last = (s + "\r\n").encode()
                    self._last_t = time.time()
            if len(buf) > 4096:
                buf = buf[-1024:]

    def get(self):
        if self._last and (time.time() - self._last_t) <= self.max_age:
            return self._last
        return None

    def close(self):
        self._stop.set()
        try:
            self.ser.close()
        except Exception:
            pass


class OctoclockGga:
    """Live position from the OctoClock-G's internal GPSDO.

    Uses hardware already in the rig — no extra receiver — but needs the
    OctoClock reachable over Ethernet, its GPS puck fitted, and GPS lock.
    """

    def __init__(self, addr=None, max_age=15.0):
        import uhd                          # lazy: only when this source is chosen
        args = f"addr={addr}" if addr else ""
        self.clk = uhd.usrp_clock.MultiUSRPClock(args)
        self.kind = f"octoclock {addr or 'auto'}"
        self.max_age = max_age
        self._last = None
        self._last_t = 0.0
        self._stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self._stop.is_set():
            try:
                s = self.clk.get_sensor("gps_gpgga", 0).to_pp_string()
                if "$" in s:
                    s = s[s.index("$"):].strip()
                    if _nmea_ok(s):
                        self._last = (s + "\r\n").encode()
                        self._last_t = time.time()
            except Exception:
                pass
            self._stop.wait(1.0)

    def get(self):
        if self._last and (time.time() - self._last_t) <= self.max_age:
            return self._last
        return None

    def close(self):
        self._stop.set()


def make_gga_source(spec):
    """Build a GGA source from a CLI spec.

      static:LAT,LON[,ALT]   fixed point (bench only)
      serial:PORT[:BAUD]     live NMEA from a receiver — use this on a drive
      octoclock[:ADDR]       live NMEA from the OctoClock-G's GPSDO
      LAT,LON[,ALT]          shorthand for static:
    """
    if not spec:
        return None
    if spec.startswith("serial:"):
        parts = spec.split(":")
        port = parts[1]
        baud = int(parts[2]) if len(parts) > 2 else 38400
        return SerialGga(port, baud)
    if spec.startswith("octoclock"):
        _, _, addr = spec.partition(":")
        return OctoclockGga(addr or None)
    if spec.startswith("static:"):
        spec = spec[len("static:"):]
    return StaticGga(*parse_latlon(spec))


GGA_INTERVAL_S = 10          # how often the client reports its position


# ── NTRIP ────────────────────────────────────────────────────────────────────
class Dechunker:
    """Strip HTTP/1.1 chunked framing from a byte stream, incrementally.

    Left in, the size lines land in the middle of correction messages and
    break every one that spans two chunks.
    """

    def __init__(self):
        self._line = b""             # partial size line
        self._left = 0               # payload bytes still due in this chunk
        self._crlf = 0               # bytes of the CRLF after it still to skip
        self.ended = None            # why no more data will come, once known

    def feed(self, data):
        out = bytearray()
        i = 0
        while i < len(data) and not self.ended:
            if self._left:
                part = data[i:i + self._left]
                out += part
                i += len(part)
                self._left -= len(part)
                if not self._left:
                    self._crlf = 2
            elif self._crlf:
                k = min(self._crlf, len(data) - i)
                i += k
                self._crlf -= k
            else:
                self._line += data[i:i + 1]
                i += 1
                if self._line.endswith(b"\n"):
                    try:
                        self._left = int(self._line.split(b";")[0], 16)
                        if not self._left:
                            self.ended = "caster ended the stream"
                    except ValueError:
                        self.ended = "bad chunk size from the caster"
                    self._line = b""
        return bytes(out)


class NtripClient:
    """Minimal NTRIP v1/v2 client. read() returns correction bytes, with any
    HTTP chunked framing (which v2 casters may use) already removed."""

    def __init__(self, spec, timeout=15, gga_source=None,
                 gga_interval=GGA_INTERVAL_S):
        parts = spec.split(":", 4)
        if len(parts) != 5:
            raise ValueError("--ntrip must be host:port:MOUNT:USER:PASS")
        host, port, mount, user, pwd = parts
        self.host, self.port, self.mount = host, int(port), mount
        self.auth = base64.b64encode(f"{user}:{pwd}".encode()).decode()
        self.timeout = timeout
        self.sock = None
        self.gga_source = gga_source
        self.gga_interval = gga_interval
        self.gga_sent = 0
        self.gga_stale = 0
        self.gga_failed = 0          # send raised — a flaky uplink
        self._gga_last_err = None
        self._stop = threading.Event()
        self._dechunk = None         # set by connect() for a chunked response
        self._at_start = True

    def connect(self):
        try:
            return self._connect()
        except Exception:
            self.close()
            raise

    def _connect(self):
        self.sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock.settimeout(self.timeout)
        req = (f"GET /{self.mount} HTTP/1.1\r\n"
               f"Host: {self.host}:{self.port}\r\n"
               f"Ntrip-Version: Ntrip/2.0\r\n"
               f"User-Agent: NTRIP gnss-rig/1.0\r\n"
               f"Authorization: Basic {self.auth}\r\n"
               f"Connection: close\r\n\r\n")
        self.sock.sendall(req.encode())
        hdr = b""
        while b"\r\n\r\n" not in hdr:
            chunk = self.sock.recv(1)
            if not chunk:
                raise ConnectionError("caster closed during handshake")
            hdr += chunk
            # An NTRIP v1 caster may send the data straight after "ICY 200 OK",
            # with no blank line to wait for. Look at the next byte: only a
            # header line or the blank line belongs to the response.
            if hdr.startswith(b"ICY 200") and hdr.endswith(b"\r\n"):
                self.sock.settimeout(1.0)
                try:
                    nxt = self.sock.recv(1, socket.MSG_PEEK)
                except socket.timeout:
                    break
                finally:
                    self.sock.settimeout(self.timeout)
                if not (nxt == b"\r" or b"A" <= nxt <= b"Z"):
                    break
            if len(hdr) > 8192:
                break
        head = hdr.decode(errors="replace")
        first = head.split("\r\n")[0]
        if "SOURCETABLE" in head.upper():
            raise ConnectionError(f"caster returned a SOURCETABLE — mountpoint "
                                  f"'{self.mount}' not found (check name/case)")
        if "401" in first:
            raise ConnectionError("401 Unauthorized — bad NTRIP credentials")
        if not ("200" in first or "ICY" in first):
            raise ConnectionError(f"unexpected caster response: {first!r}")
        for line in head.lower().split("\r\n"):
            if line.startswith("transfer-encoding:") and "chunked" in line:
                self._dechunk = Dechunker()
        self.sock.settimeout(1.0)    # so a caller can notice a stop request
        print(f"[ntrip] connected to {self.host}:{self.port}/{self.mount}  "
              f"({first.strip()})")
        if self.gga_source is not None:
            print(f"[ntrip] GGA source: {self.gga_source.kind}, every "
                  f"{self.gga_interval}s")
            self._send_gga()
            threading.Thread(target=self._gga_loop, daemon=True).start()
        else:
            print("[ntrip] WARNING: no GGA source — PointPerfect localized (NEAR) "
                  "mountpoints will not stream without a periodic GGA")
        return self

    def _send_gga(self):
        try:
            g = self.gga_source.get()
        except Exception:
            g = None
        if not g:
            self.gga_stale += 1
            return
        try:
            self.sock.sendall(g)
            self.gga_sent += 1
        except OSError as exc:
            self.gga_failed += 1
            self._gga_last_err = f"{type(exc).__name__}: {exc}"

    def _gga_loop(self):
        while not self._stop.wait(self.gga_interval):
            self._send_gga()

    def read(self, n=4096):
        """Correction bytes, or b"" if none arrived within the timeout.

        Raises ConnectionError when the caster closes the connection. recv()
        reports that as b"" too, and treating it as "nothing yet" would spin
        at 100% CPU beside the RF threads and never reconnect.
        """
        if self._dechunk and self._dechunk.ended:
            raise ConnectionError(self._dechunk.ended)
        try:
            data = self.sock.recv(n)
        except socket.timeout:
            return b""
        if not data:
            raise ConnectionError("caster closed the connection")
        if self._at_start:           # the blank line after a v1 "ICY 200 OK"
            self._at_start = False
            if data.startswith(b"\r\n") and self._dechunk is None:
                data = data[2:]
        return self._dechunk.feed(data) if self._dechunk else data

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except Exception:
            pass


# ── recorder ─────────────────────────────────────────────────────────────────
def record_corrections(ntrip_spec, out_path, duration, gga_source=None,
                       stop_evt=None, quiet=False, result=None, client=None):
    """Capture corrections to a timestamped JSONL log; auto-detect the format.

    Safe to run in a thread beside the RF capture — that is the point: the two
    must come from the same drive and share a start instant. Pass an already
    connected `client` to keep a slow or failing login out of the capture.
    """
    res = result if result is not None else {}
    stop_evt = stop_evt or threading.Event()
    cli = client or NtripClient(ntrip_spec, gga_source=gga_source).connect()
    mount = cli.mount
    t0 = time.time()
    started_utc = datetime.now(timezone.utc).isoformat()
    n = nbytes = drops = 0
    sent = stale = failed = 0        # GGA counts, summed over every connection
    last_err = None
    pending, sniff, fmt = [], b"", None
    header_written = False

    def retire(c):
        nonlocal sent, stale, failed, last_err
        c.close()
        sent += c.gga_sent
        stale += c.gga_stale
        failed += c.gga_failed
        last_err = c._gga_last_err or last_err

    def write_header(f):
        f.write(json.dumps({
            "_header": "cmfix correction log v2",
            "started_utc": started_utc,
            "mount": mount,
            "format": fmt or "UNKNOWN",
            "gga_source": gga_source.kind if gga_source else None,
        }) + "\n")
        for r in pending:
            f.write(json.dumps(r) + "\n")
        pending.clear()

    try:
        # Line-buffered: if UHD aborts the process, the log so far survives.
        with open(out_path, "w", buffering=1) as f:
            while time.time() - t0 < duration and not stop_evt.is_set():
                # A caster CAN and DOES drop the connection mid-capture
                # (observed at t+68 s of a 600 s run). The RF carries on
                # regardless, so reconnect with backoff instead of dying.
                try:
                    data = cli.read()
                except OSError as exc:
                    drops += 1
                    retire(cli)
                    tries = 0
                    while True:
                        left = duration - (time.time() - t0)
                        back = min(2.0 * (tries + 1), 15.0)
                        if left <= back:
                            break
                        if not quiet:
                            print(f"\n[corr] no caster connection "
                                  f"({type(exc).__name__}: {exc}) at "
                                  f"{time.time()-t0:.0f}s — retrying in "
                                  f"{back:.0f}s ({left:.0f}s of capture left)")
                        if stop_evt.wait(back):
                            break
                        tries += 1
                        new = NtripClient(ntrip_spec, gga_source=gga_source)
                        try:
                            cli = new.connect()
                        except OSError as exc2:
                            new.close()
                            exc = exc2
                            continue
                        if not quiet:
                            print(f"[corr] reconnected (drop #{drops})")
                        break
                    if cli._stop.is_set():       # gave up: time ran out
                        cli = None
                        break
                    continue
                if not data:
                    continue
                rec = {"t": round(time.time() - t0, 4),
                       "d": base64.b64encode(data).decode()}
                n += 1
                nbytes += len(data)
                if header_written:
                    f.write(json.dumps(rec) + "\n")
                    continue
                pending.append(rec)
                sniff += data
                fmt = sniff_correction_format(sniff)
                if fmt or len(sniff) >= 4096:
                    write_header(f)
                    header_written = True
                    if not quiet:
                        print(f"[corr] format detected: {fmt or 'UNKNOWN'}")
            if not header_written:
                write_header(f)
    finally:
        if cli is not None:
            retire(cli)
        res.update({"path": os.path.basename(out_path),
                    "format": fmt or "UNKNOWN",
                    "started_utc": started_utc, "chunks": n, "bytes": nbytes,
                    "mount": mount,
                    "gga_source": gga_source.kind if gga_source else None,
                    "gga_sent": sent, "gga_stale": stale,
                    "gga_failed": failed, "drops": drops})
    if not quiet:
        print(f"[corr] {out_path}: {n} chunks, {nbytes:,} bytes, "
              f"format {fmt or 'UNKNOWN'}, GGA sent {sent}"
              + (f", {drops} connection drop(s)" if drops else ""))
        if not n:
            print("[corr] WARNING: the caster sent NOTHING. This capture has "
                  "no corrections.")
        # A localized mount serves in proportion to the GGA it receives, so a
        # GGA shortfall is the first thing to check when the yield looks thin.
        want = max(int((time.time() - t0) / GGA_INTERVAL_S), 1)
        if gga_source is not None and (sent < want * 0.8 or failed):
            print(f"[corr] WARNING: only {sent} of ~{want} expected GGA were "
                  f"sent ({failed} send failures, {stale} stale).")
            if last_err:
                print(f"[corr]          last send error: {last_err}")
            print("[corr]          A localized (NEAR) mount streams in "
                  "proportion to the GGA it gets, so")
            print("[corr]          check the uplink used during this capture.")
    return res
