#!/usr/bin/env python3
"""test_corrections.py — the NTRIP client against a local fake caster."""

import base64
import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import corrections as C                                        # noqa: E402


def frame(payload):
    h = bytes([0xD3, len(payload) >> 8, len(payload) & 255]) + payload
    return h + C._crc24q(h).to_bytes(3, "big")


DATA = frame(bytes(range(40))) + frame(bytes(range(90)))


class Caster:
    """Serves one scripted reply per connection, then closes it."""

    def __init__(self, *replies):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.spec = f"127.0.0.1:{self.sock.getsockname()[1]}:M:u:p"
        self.replies, self.count = replies, 0
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                c.recv(4096)
                parts = self.replies[min(self.count, len(self.replies) - 1)]
                self.count += 1
                for part in parts:
                    if isinstance(part, bytes):
                        c.sendall(part)
                    else:
                        time.sleep(part)

    def close(self):
        self.sock.close()


def read_all(spec):
    got = b""
    with contextlib.redirect_stdout(io.StringIO()):
        cli = C.NtripClient(spec, timeout=3).connect()
    with contextlib.suppress(ConnectionError):
        while True:
            got += cli.read()
    cli.close()
    return got


OK = b"HTTP/1.1 200 OK\r\n"


class TestClient(unittest.TestCase):
    def check(self, *parts):
        caster = Caster(parts)
        self.addCleanup(caster.close)
        self.assertEqual(read_all(caster.spec), DATA)

    def test_plain(self):
        self.check(OK + b"\r\n" + DATA)

    def test_chunked_framing_is_removed(self):
        a, b = DATA[:50], DATA[50:]          # splits a message across chunks
        body = b"%x\r\n%s\r\n%X;x=1\r\n%s\r\n" % (len(a), a, len(b), b)
        head = OK + b"Transfer-Encoding: chunked\r\n\r\n"
        self.check(head + body + b"0\r\n\r\n")
        self.check(head, *[body[i:i + 1] for i in range(len(body))])

    def test_ntrip_v1_replies(self):
        self.check(b"ICY 200 OK\r\n" + DATA)                  # data at once
        self.check(b"ICY 200 OK\r\n\r\n" + DATA)
        self.check(b"ICY 200 OK\r\nServer: x\r\n\r\n" + DATA)

    def test_refusals(self):
        for reply in (b"HTTP/1.1 401 Unauthorized\r\n\r\n",
                      b"SOURCETABLE 200 OK\r\n\r\n",
                      OK + b"Content-Type: gnss/sourcetable\r\n\r\n"):
            caster = Caster((reply,))
            self.addCleanup(caster.close)
            with self.subTest(reply), self.assertRaises(ConnectionError):
                C.NtripClient(caster.spec).connect()
        with self.assertRaises(ValueError):
            C.NtripClient("host:2101:MOUNT")


class TestRecord(unittest.TestCase):
    def test_reconnects_after_a_clean_close(self):
        caster = Caster((OK + b"\r\n" + DATA,), (OK + b"\r\n" + DATA, 30))
        self.addCleanup(caster.close)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "corrections.jsonl")
            cpu = time.process_time()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                res = C.record_corrections(caster.spec, path, 4,
                                           gga_source=C.StaticGga(1, 2))
            cpu = time.process_time() - cpu
            with open(path) as fh:
                lines = [json.loads(line) for line in fh]
        self.assertEqual(lines[0]["format"], "RTCM3")
        self.assertEqual(b"".join(base64.b64decode(r["d"]) for r in lines[1:]),
                         DATA * 2)
        self.assertEqual((res["drops"], res["gga_sent"]), (1, 2))
        self.assertNotIn("WARNING", out.getvalue())
        self.assertLess(cpu, 1.0, "spinning on a closed connection")

    def test_stop_request_is_prompt(self):
        caster = Caster((OK + b"\r\n", 30))
        self.addCleanup(caster.close)
        stop = threading.Event()
        threading.Timer(0.3, stop.set).start()
        with tempfile.TemporaryDirectory() as d:
            t = time.time()
            C.record_corrections(caster.spec, os.path.join(d, "c"), 60,
                                 stop_evt=stop, quiet=True)
            self.assertLess(time.time() - t, 3)


class TestGga(unittest.TestCase):
    def test_minutes_never_reach_sixty(self):
        s = C.nmea_gga(36.99999999, -121.99999999, 30).decode()
        self.assertIn(",3700.0000,N,12200.0000,W,", s)
        self.assertTrue(C._nmea_ok(s))
        self.assertIn(",3352.8000,S,15112.6000,E,", C.nmea_gga(-33.88, 151.21).decode())

    def test_specs(self):
        self.assertEqual(C.make_gga_source("static:-33.9,151.2").pos, (-33.9, 151.2, 0.0))
        self.assertRaises(ValueError, C.make_gga_source, "151.2,-33.9")


if __name__ == "__main__":
    unittest.main()
