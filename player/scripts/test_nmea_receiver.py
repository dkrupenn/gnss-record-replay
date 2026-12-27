#!/usr/bin/env python3
"""
test_nmea_receiver.py — unit tests for the NMEA adapter, nmea_receiver.py.

Everything here runs on synthetic sentences with no receiver. What it guards:

  * GGA fix quality is the only RTK state NMEA has: 4 FIXED, 5 FLOAT, and
    everything else none, including DGPS
  * a sentence that fails its checksum is counted and dropped, never parsed
  * values NMEA does not carry (carrier lock, corrections used) stay None,
    so a run cannot read as "zero carrier locks"
  * GSV signal IDs decide the band, and a receiver without them is band 1
  * time-to-FIXED and FIXED duty come out of replay_corrections.Monitor the
    same way they do for a u-blox receiver

Run:  python3 test_nmea_receiver.py
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import nmea_receiver as N
import receivers
import replay_corrections as R


def nmea(body):
    """One sentence with its checksum, as a receiver sends it."""
    cs = 0
    for ch in body:
        cs ^= ord(ch)
    return f"${body}*{cs:02X}\r\n".encode()


def gga(q, t="123519.00", sv=12, age="", sep="-30.0",
        lat="5130.0000", ns="N", lon="00015.0000", ew="W"):
    return nmea(f"GNGGA,{t},{lat},{ns},{lon},{ew},{q},{sv:02d},0.9,10.0,M,"
                f"{sep},M,{age},")


def gsa(svs, mode=3, system=1, talker="GN"):
    slots = [f"{s:02d}" for s in svs] + [""] * (12 - len(svs))
    return nmea(f"{talker}GSA,A,{mode}," + ",".join(slots)
                + f",1.2,0.9,0.8,{system:X}")


def gsv(talker, sats, sig=None):
    body = f"{talker}GSV,1,1,{len(sats):02d}"
    for sv, cno in sats:
        body += f",{sv:02d},45,123,{'' if cno is None else cno}"
    if sig is not None:
        body += f",{sig:X}"
    return nmea(body)


def rmc(t="123519.00", d="251226"):
    return nmea(f"GNRMC,{t},A,5130.0000,N,00015.0000,W,0.0,0.0,{d},,,R,V")


def epochs(parser, *lines):
    """Feed lines; return the Epochs that came out."""
    out = []
    for line in lines:
        out += [rec for kind, rec in parser.feed(line) if kind == "epoch"]
    return out


class FakePort:
    """Stands in for serial.Serial: hands out chunks, then sets stop."""

    def __init__(self, chunks=(), stop=None):
        self.chunks, self.stop = list(chunks), stop
        self.written = b""

    def read(self, n):
        if self.chunks:
            return self.chunks.pop(0)
        if self.stop is not None:
            self.stop.set()
        return b""

    def reset_input_buffer(self):
        pass

    def write(self, data):
        self.written += data

    def close(self):
        pass


def receiver(port):
    with mock.patch.object(receivers.serial, "Serial",
                           lambda *a, **k: port):
        return N.NmeaReceiver("/dev/fake", 115200)


class TestChecksum(unittest.TestCase):
    def test_good_sentence_parses(self):
        talker, kind, f = N.sentence(gga(4))
        self.assertEqual((talker, kind, f[5]), ("GN", "GGA", "4"))

    def test_lowercase_checksum_is_accepted(self):
        line = gga(4).decode().strip()
        self.assertTrue(N.sentence(line[:-2] + line[-2:].lower()))

    def test_corrupted_sentence_is_counted_and_dropped(self):
        p = N.NmeaParser()
        bad = gga(4).replace(b",4,", b",5,")
        self.assertEqual(p.feed(bad), [])
        self.assertEqual((p.bad_checksums, p.sentences), (1, 0))

    def test_missing_checksum_is_bad(self):
        p = N.NmeaParser()
        self.assertEqual(p.feed(b"$GNGGA,123519.00,,,,,4,12,,,,,,,"), [])
        self.assertEqual(p.bad_checksums, 1)

    def test_bad_checksum_never_changes_the_rtk_state(self):
        eps = epochs(N.NmeaParser(), gga(5), gga(4).replace(b",4,", b",1,"),
                     gga(5))
        self.assertEqual([e.carr for e in eps], [1, 1])

    def test_non_nmea_is_ignored_and_not_counted(self):
        p = N.NmeaParser()
        for line in (b"", b"\xb5b\x01\x07\x5c\x00", b"$GN*00", b"hello"):
            self.assertEqual(p.feed(line), [])
        self.assertEqual((p.bad_checksums, p.sentences), (0, 0))

    def test_binary_before_the_dollar_is_skipped(self):
        p = N.NmeaParser()
        [ep] = epochs(p, b"\xb5b\x01\x07" + gga(4))
        self.assertEqual(ep.carr, 2)

    def test_other_sentences_prove_life(self):
        self.assertEqual(N.NmeaParser().feed(nmea("GNVTG,,T,,M,0.0,N,0.0,K,A")),
                         [(None, None)])


class TestFixQuality(unittest.TestCase):
    def test_transitions(self):
        eps = epochs(N.NmeaParser(), *(gga(q) for q in (1, 5, 4, 5, 0)))
        self.assertEqual([e.carr for e in eps], [0, 1, 2, 1, 0])
        self.assertEqual([e.fix for e in eps], [3, 3, 3, 3, 0])
        self.assertEqual([e.diff_soln for e in eps], [0, 1, 1, 1, 0])

    def test_dgps_is_not_rtk(self):
        [ep] = epochs(N.NmeaParser(), gga(2))
        self.assertEqual((ep.carr, ep.diff_soln), (0, 1))

    def test_dead_reckoning_is_not_a_gnss_fix(self):
        [ep] = epochs(N.NmeaParser(), gga(6))
        self.assertEqual((ep.fix, ep.carr), (1, 0))
        self.assertEqual(ep.position, (None,) * 5)

    def test_no_fix_has_no_position(self):
        [ep] = epochs(N.NmeaParser(), gga(0))
        self.assertEqual(ep.position, (None,) * 5)

    def test_empty_quality_is_unknown_not_none(self):
        [ep] = epochs(N.NmeaParser(), gga(""))
        self.assertEqual((ep.fix, ep.carr, ep.diff_soln), (None, None, None))

    def test_2d_from_gsa(self):
        [ep] = epochs(N.NmeaParser(), gsa([1, 2, 3], mode=2), gga(1))
        self.assertEqual(ep.fix, 2)


class TestSatellitesUsed(unittest.TestCase):
    def test_union_across_systems_keeps_same_numbers_apart(self):
        # GPS 1-3 and Galileo 1-2 share PRNs; they are five satellites.
        [ep] = epochs(N.NmeaParser(), gsa([1, 2, 3], system=1),
                      gsa([65, 66], system=2), gsa([1, 2], system=3), gga(4))
        self.assertEqual(ep.num_sv, 7)

    def test_talker_gives_the_system_without_the_4_10_field(self):
        line = nmea("GPGSA,A,3,01,02,03,,,,,,,,,,1.2,0.9,0.8")
        p = N.NmeaParser()
        epochs(p, line, nmea("GLGSA,A,3,01,02,,,,,,,,,,,1.2,0.9,0.8"), gga(1))
        self.assertEqual(p.used, {(1, 1), (1, 2), (1, 3), (2, 1), (2, 2)})

    def test_falls_back_to_gga_without_gsa(self):
        [ep] = epochs(N.NmeaParser(), gga(1, sv=9))
        self.assertEqual(ep.num_sv, 9)

    def test_gsa_applies_at_the_next_gga(self):
        p = N.NmeaParser()
        a, b = epochs(p, gsa([1, 2, 3]), gga(1), gsa([1, 2, 3, 4, 5]), gga(1))
        self.assertEqual((a.num_sv, b.num_sv), (3, 5))


class TestSignals(unittest.TestCase):
    def signals(self, *lines):
        out = []
        for line in lines + (gga(4),):
            out += [r for k, r in self.p.feed(line) if k == "signals"]
        return {(s.gnss, s.sv, s.sig, s.band, s.cno) for s in out[0]}

    def setUp(self):
        self.p = N.NmeaParser()

    def test_signal_id_sets_the_band(self):
        got = self.signals(gsv("GP", [(5, 45)], sig=1),
                           gsv("GP", [(5, 40)], sig=6),
                           gsv("GA", [(11, 42)], sig=7),
                           gsv("GA", [(11, 39)], sig=2),
                           gsv("GB", [(19, 41)], sig=0xB))
        self.assertEqual(got, {(1, 5, 1, 1, 45), (1, 5, 6, 2, 40),
                               (3, 11, 7, 1, 42), (3, 11, 2, 2, 39),
                               (4, 19, 0xB, 2, 41)})

    def test_no_signal_id_is_band_1(self):
        got = self.signals(gsv("GP", [(5, 45), (7, 30), (9, 41), (13, 38)]))
        self.assertEqual({b for _, _, _, b, _ in got}, {1})
        self.assertEqual(len(got), 4)

    def test_unknown_signal_id_is_band_1(self):
        got = self.signals(gsv("GP", [(5, 45)], sig=0xE))
        self.assertEqual(got, {(1, 5, 0xE, 1, 45)})

    def test_untracked_satellite_has_no_cno(self):
        got = self.signals(gsv("GP", [(5, None)], sig=1))
        self.assertEqual(got, {(1, 5, 1, 1, None)})

    def test_repeated_gsv_counts_once(self):
        got = self.signals(gsv("GP", [(5, 45)], sig=1),
                           gsv("GP", [(5, 46)], sig=1))
        self.assertEqual(got, {(1, 5, 1, 1, 46)})

    def test_signals_reset_each_epoch(self):
        self.signals(gsv("GP", [(5, 45)], sig=1))
        self.assertEqual(self.p.feed(gga(4))[0][0], "epoch")


class TestTimeAndPosition(unittest.TestCase):
    def test_utc_and_itow_from_rmc(self):
        [ep] = epochs(N.NmeaParser(), rmc(), gga(4))
        self.assertEqual(ep.utc, datetime(2026, 12, 25, 12, 35, 19,
                                          tzinfo=timezone.utc))
        # A Friday: five days into the GPS week, plus 18 s of leap seconds.
        self.assertEqual(ep.itow, (5 * 86400 + 45319 + 18) * 1000)

    def test_utc_from_zda(self):
        [ep] = epochs(N.NmeaParser(), nmea("GNZDA,123519.00,25,12,2026,00,00"),
                      gga(4))
        self.assertEqual(ep.utc.date().isoformat(), "2026-12-25")

    def test_no_date_no_time(self):
        [ep] = epochs(N.NmeaParser(), gga(4))
        self.assertEqual((ep.utc, ep.itow), (None, None))

    def test_gga_just_after_midnight_takes_the_next_day(self):
        [ep] = epochs(N.NmeaParser(), rmc("235959.50", "251226"),
                      gga(4, t="000000.50"))
        self.assertEqual(ep.utc.isoformat(), "2026-12-26T00:00:00.500000+00:00")

    def test_gga_just_before_midnight_keeps_the_day(self):
        [ep] = epochs(N.NmeaParser(), rmc("000000.00", "261226"),
                      gga(4, t="235959.00"))
        self.assertEqual(ep.utc.date().isoformat(), "2026-12-25")

    def test_position_signs_and_ellipsoidal_height(self):
        [ep] = epochs(N.NmeaParser(), gga(4))
        lat, lon, h, hacc, vacc = ep.position
        self.assertAlmostEqual(lat, 51.5, places=8)
        self.assertAlmostEqual(lon, -0.25, places=8)
        self.assertEqual((h, hacc, vacc), (-20.0, None, None))

    def test_south_east(self):
        [ep] = epochs(N.NmeaParser(), gga(4, ns="S", ew="E"))
        self.assertLess(ep.position[0], 0)
        self.assertGreater(ep.position[1], 0)

    def test_no_geoid_separation_no_height(self):
        [ep] = epochs(N.NmeaParser(), gga(4, sep=""))
        self.assertIsNone(ep.position[2])
        self.assertIsNotNone(ep.position[0])

    def test_correction_age_buckets(self):
        self.assertEqual([N.age_bucket(s) for s in
                          (None, 0.4, 1.0, 4.9, 119.9, 120, 600)],
                         [0, 1, 2, 3, 11, 12, 12])
        [ep] = epochs(N.NmeaParser(), gga(4, age="1.5"))
        self.assertEqual(ep.corr_age, 2)


class TestAdapter(unittest.TestCase):
    def test_reads_sentences_split_across_reads(self):
        stop = threading.Event()
        stream = b"".join([gsv("GP", [(5, 45)], sig=1), gga(5),
                           gsv("GP", [(5, 44)], sig=1), gga(4)])
        chunks = [stream[i:i + 7] for i in range(0, len(stream), 7)]
        rx = receiver(FakePort(chunks, stop))
        got = list(rx.read(stop))
        self.assertEqual([k for k, _ in got],
                         [None, "signals", "epoch", None, "signals", "epoch"])
        self.assertEqual([r.carr for k, r in got if k == "epoch"], [1, 2])

    def test_alive_finds_a_sentence_behind_noise(self):
        rx = receiver(FakePort([b"\x00\xff\xb5b", b"\r\n" + gga(1)[:20],
                                gga(1)[20:]]))
        ok, why = rx.alive(timeout=1.0)
        self.assertTrue(ok, why)
        self.assertIn("GNGGA", why)

    def test_alive_names_a_wrong_baud(self):
        rx = receiver(FakePort([b"\x00\xff\x13\x80" * 30]))
        ok, why = rx.alive(timeout=0.2)
        self.assertFalse(ok)
        self.assertIn("--baud", why)

    def test_alive_on_silence(self):
        ok, why = receiver(FakePort()).alive(timeout=0.2)
        self.assertFalse(ok)
        self.assertIn("nothing received", why)

    def test_no_control(self):
        rx = receiver(FakePort())
        self.assertFalse(rx.carrier_lock or rx.corrections)
        with mock.patch("builtins.print") as out:
            self.assertFalse(rx.cold_start())
            self.assertTrue(rx.configure("SPARTN", "USB"))
        said = " ".join(str(c) for c in out.call_args_list)
        self.assertIn("manual", said)
        self.assertIn("RTCM", said)

    def test_corrections_are_written_through(self):
        port = FakePort()
        receiver(port).write(b"\xd3\x00\x13")
        self.assertEqual(port.written, b"\xd3\x00\x13")

    def test_close_reports_bad_checksums(self):
        rx = receiver(FakePort())
        rx.parser.feed(gga(4).replace(b",4,", b",5,"))
        with mock.patch("builtins.print") as out:
            rx.close()
        self.assertIn("checksum", str(out.call_args_list))


class TestMonitor(unittest.TestCase):
    """The NMEA epoch stream through the same scoring a u-blox run gets."""

    def run_monitor(self, lines):
        clock = [1000.0]
        rx = receiver(FakePort())
        with mock.patch.object(R.time, "time", lambda: clock[0]):
            mon = R.Monitor(rx, threading.Event())
            p = N.NmeaParser()
            for line in lines:
                for kind, rec in p.feed(line):
                    if kind == "signals":
                        mon._signals(rec)
                    elif kind == "epoch":
                        clock[0] += 1.0
                        mon._epoch(rec)
        return mon

    def test_time_to_fixed_and_duty(self):
        mon = self.run_monitor([gga(q) for q in (1, 1, 5, 4, 4, 5, 4, 4)])
        self.assertEqual((mon.first_float, mon.first_fixed), (3.0, 4.0))
        self.assertEqual(mon.duty(), (6 / 8, 4 / 8))
        self.assertEqual(mon.duty_after_fix(), (4 / 5, 5))

    def test_unreported_values_stay_none(self):
        mon = self.run_monitor([rmc(), gsv("GP", [(5, 45)], sig=6), gga(4)])
        row = dict(zip(R.CSV_HEADER.split(","), mon.series[0]))
        self.assertEqual(len(mon.series[0]), len(R.CSV_HEADER.split(",")))
        for col in ("band1", "band2", "sigSpartn", "corUsed", "timeOK",
                    "lost1", "lost2", "hAcc_m", "vAcc_m"):
            self.assertIsNone(row[col], col)
        self.assertEqual((row["carrSoln"], row["sigTotal"]), (2, 1))
        self.assertIsNotNone(row["itow_ms"])
        s = mon.snapshot()
        self.assertEqual((s["b1"], s["b2"], s["cor_msgs"], s["cor_used"]),
                         (None, None, None, None))
        self.assertEqual((s["b1_any"], s["b2_any"], s["b2_cno"]), (0, 1, 45))

    def test_progress_columns_stay_one_token(self):
        self.assertEqual(R.n_or_dash(None, "2d") + "/" +
                         R.n_or_dash(None, "<2d"), " -/- ")
        self.assertEqual(R.n_or_dash(7, "5d"), "    7")

    def test_run_consumes_the_adapter(self):
        stop = threading.Event()
        rx = receiver(FakePort([gga(1) + gga(5), gga(4)], stop))
        mon = R.Monitor(rx, stop)
        mon.run()
        self.assertEqual([r[2] for r in mon.series], [0, 1, 2])
        self.assertIsNotNone(mon.first_fixed)


class TestSelection(unittest.TestCase):
    """--receiver and CMFIX_RECEIVER reach replay_corrections.py."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="nmea-")
        with open(os.path.join(self.tmp.name, "corrections.jsonl"), "w") as f:
            f.write('{"_header": true, "format": "RTCM3", "mount": "T",'
                    ' "started_utc": "2026-01-01T00:00:00+00:00"}\n'
                    '{"t": 0.5, "d": "0wAT"}\n')
        with open(os.path.join(self.tmp.name, "L1.sc8"), "wb") as f:
            f.write(bytes(4000))
        with open(os.path.join(self.tmp.name, "run.json"), "w") as f:
            json.dump({"fmt": "sc8", "utc_rf_start": "2026-01-01T00:00:00+00:00",
                       "legs": [{"file": "L1.sc8", "rate_sps": 1000}] * 2}, f)

    def tearDown(self):
        self.tmp.cleanup()

    def replay(self, *args, env=None):
        e = dict(os.environ)
        e.pop("CMFIX_RECEIVER", None)
        e.update(env or {})
        r = subprocess.run([sys.executable,
                            os.path.join(HERE, "replay_corrections.py"),
                            "--load", self.tmp.name, "--port", "/dev/null",
                            "--now", "--dry-run", "--min-band2", "8", *args],
                           capture_output=True, text=True, env=e, timeout=60)
        return r.returncode, r.stdout + r.stderr

    def test_nmea_drops_the_band2_gate(self):
        rc, out = self.replay("--receiver", "nmea")
        self.assertEqual(rc, 0, out)
        self.assertIn("--min-band2 ignored", out)

    def test_ublox_is_the_default(self):
        rc, out = self.replay()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("--min-band2 ignored", out)

    def test_env_selects(self):
        rc, out = self.replay(env={"CMFIX_RECEIVER": "nmea"})
        self.assertEqual(rc, 0, out)
        self.assertIn("--min-band2 ignored", out)

    def test_bad_env_is_refused(self):
        rc, out = self.replay(env={"CMFIX_RECEIVER": "other"})
        self.assertNotEqual(rc, 0)
        self.assertIn("other", out)


if __name__ == "__main__":
    unittest.main()
