#!/usr/bin/env python3
"""test_orchestration.py — run_cmfix.sh, repeat_cmfix.sh and sweep_level.sh.

The real scripts and the real programs they start, against simulated radios
and a simulated attenuator (simulated/) and an NMEA receiver on a
pseudo-terminal."""

import base64
import json
import os
import pty
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tty
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SIM = os.path.join(HERE, "simulated")
RATE = 1e6
RF_START = "2026-01-01T00:00:00+00:00"


def nmea(body):
    cs = 0
    for ch in body:
        cs ^= ord(ch)
    return f"${body}*{cs:02X}\r\n".encode()


class NmeaDevice(threading.Thread):
    """A receiver that floats, then fixes `fix_after` s after the corrections
    start arriving. Keeps everything written to it."""

    def __init__(self, fix_after=1.0, silent=False):
        super().__init__(daemon=True)
        self.fix_after, self.silent = fix_after, silent
        self.fd, self.slave = pty.openpty()
        tty.setraw(self.slave)
        os.set_blocking(self.fd, False)
        self.port = os.ttyname(self.slave)
        self.got, self.stop, self.t_corr = b"", False, None
        self.start()

    def run(self):
        k = 0
        while not self.stop:
            try:
                data = os.read(self.fd, 65536)
                self.got += data
                self.t_corr = time.time()       # of the latest correction
            except OSError:
                data = b""
            if data and not getattr(self, "t_first", None):
                self.t_first = time.time()
            # A new run cold-starts it: forget the old fix once corrections
            # have stopped for a while.
            if self.t_corr and time.time() - self.t_corr > 2:
                self.t_corr = self.t_first = None
            q = 1
            if self.t_corr:
                q = 4 if time.time() - self.t_first > self.fix_after else 5
            if not self.silent:
                k += 1
                s = k % 86400
                hms = f"{s // 3600:02d}{s // 60 % 60:02d}{s % 60:02d}.00"
                try:
                    os.write(self.fd, nmea(
                        f"GNRMC,{hms},A,5130.0000,N,00015.0000,W,0,0,010126,,,"
                        f"R,V") + nmea(
                        f"GNGGA,{hms},5130.0000,N,00015.0000,W,{q},12,0.9,"
                        f"10.0,M,45.0,M,1.0,"))
                except OSError:
                    pass
            time.sleep(0.1)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="orch-")
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.cap = os.path.join(self.tmp, "my cap")     # a space, on purpose
        # Its own radios, so that tests can run side by side.
        uid = os.path.basename(self.tmp)
        self.serials = f"{uid}A,{uid}B"
        self.make_capture()
        self.atten = os.path.join(self.tmp, "atten.json")
        self.put_atten(db=90.0)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("CMFIX_")}
        self.env.update(
            CMFIX_PORT="/dev/none", CMFIX_SERIALS=self.serials,
            CMFIX_OUT=os.path.join(self.tmp, "out"),
            CMFIX_LOCK=os.path.join(self.tmp, "lock"), CMFIX_HEARTBEAT="1",
            CMFIX_BAUD="115200", CMFIX_RECEIVER="nmea",
            UHD_PYTHON=sys.executable, PYTHONPATH=SIM, SIM_ATTEN=self.atten,
            PATH=os.path.dirname(sys.executable) + ":" + os.environ["PATH"])

    def put_atten(self, **st):
        with open(self.atten, "w") as f:
            json.dump(st, f)

    def levels(self):
        with open(self.atten) as f:
            return json.load(f).get("log", [])

    def make_capture(self, seconds=4, corrections=True, **meta):
        os.makedirs(self.cap, exist_ok=True)
        legs = []
        for leg, freq in (("L1", 1584.5e6), ("L2", 1223e6)):
            n = int(seconds * RATE)
            with open(os.path.join(self.cap, f"{leg}.sc8"), "wb") as f:
                f.write(bytes(2 * n))
            legs.append({"leg": leg, "file": f"{leg}.sc8", "freq_hz": freq,
                         "rate_sps": RATE, "samples": n})
        run = {"status": "complete", "fmt": "sc8", "mcr": RATE, "legs": legs,
               "measured_offset_ns": 0.0, "utc_rf_start": RF_START}
        path = os.path.join(self.cap, "corrections.jsonl")
        self.sent = []
        if corrections:
            run["corrections"] = {"format": "RTCM3", "chunks": 7,
                                  "started_utc": RF_START}
            with open(path, "w") as f:
                f.write('{"_header": "x", "format": "RTCM3", "mount": "M"}\n')
                for i in range(int(seconds * 2 - 1)):
                    d = b"\xd3" + bytes([i]) * 40
                    self.sent.append(d)
                    f.write(json.dumps({"t": i / 2, "d":
                                        base64.b64encode(d).decode()}) + "\n")
        elif os.path.exists(path):
            os.unlink(path)
        with open(os.path.join(self.cap, "run.json"), "w") as f:
            json.dump({**run, **meta}, f)

    def device(self, **k):
        dev = NmeaDevice(**k)
        self.env["CMFIX_PORT"] = dev.port
        self.addCleanup(setattr, dev, "stop", True)
        return dev

    def sh(self, script, *args, timeout=150, **env):
        r = subprocess.run(["bash", os.path.join(HERE, script), *args],
                           capture_output=True, text=True, timeout=timeout,
                           env={**self.env, **env})
        return r.returncode, r.stdout + r.stderr

    def run_sh(self, *args, **k):
        return self.sh("run_cmfix.sh", *args, **k)


class TestArguments(Base):
    def dry(self, *args, **env):
        return self.run_sh(*args, "--dry-run", **env)

    def test_flags_in_any_position_and_both_forms(self):
        rc, out = self.dry("--duration=600", "40", "--hold", "180", "tag",
                           self.cap + "/", "--soak", "--receiver=ublox")
        self.assertEqual(rc, 0, out)
        for want in ("atten=40", "duration=600 hold=180", "soak=1", "tag=tag",
                     f"capture={self.cap}\n", "receiver=ublox", "min_band2=8"):
            self.assertIn(want, out)
        self.assertEqual(self.levels(), [])

    def test_refusals(self):
        for args, why in (
                (("40", "tag"), "needs <attenuation"),
                (("4O", "tag", self.cap), "number of dB"),
                (("40", "../x", self.cap), "tag may hold"),
                (("40", "t", self.cap, "--hold", "3m"), "whole number"),
                (("40", "t", self.cap, "--wirefmt", "sc12"), "sc16 or sc8"),
                (("40", "t", self.cap, "--receiver", "x"), "ublox or nmea"),
                (("40", "t", self.cap, "--nope"), "unknown option"),
                (("40", "t", self.cap, "--ab", "1,2", "--soak"), "combined"),
                (("manual", "t", self.cap), "set CMFIX_GAINS"),
                (("40", "t", self.tmp + "/none"), "no such capture")):
            with self.subTest(args):
                rc, out = self.dry(*args)
                self.assertEqual(rc, 1, out)
                self.assertIn(why, out)

    def test_hardware_must_be_named(self):
        for var in ("CMFIX_PORT", "CMFIX_SERIALS"):
            rc, out = self.dry("40", "t", self.cap, **{var: ""})
            self.assertEqual(rc, 1)
            self.assertIn(f"set {var}", out)

    def test_hold_that_cannot_fit(self):
        _, out = self.dry("40", "t", self.cap, "--hold", "180", "--duration",
                          "180")
        self.assertIn("leaves no room", out)

    def test_capture_checks(self):
        rc, out = self.dry("40", "t", self.cap)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("WARNING", out)        # sc8: two bytes per sample
        self.make_capture(measured_offset_ns=479.0)
        rc, out = self.dry("40", "t", self.cap)
        self.assertEqual(rc, 1)
        self.assertIn("479.0 ns apart", out)
        self.make_capture(corrections=False)
        rc, out = self.dry("40", "t", self.cap)
        self.assertEqual(rc, 1)
        self.assertIn("--rf-only", out)
        self.assertEqual(self.dry("40", "t", self.cap, "--rf-only")[0], 0)
        os.unlink(os.path.join(self.cap, "L2.sc8"))
        self.assertIn("missing leg file",
                      self.dry("40", "t", self.cap, "--rf-only")[1])


class TestRun(Base):
    def test_a_complete_measurement(self):
        dev = self.device()
        rc, out = self.run_sh("40", "one", self.cap)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.levels(), [40.0])
        self.assertEqual(dev.got, b"".join(self.sent))
        self.assertRegex(out, r"time to FIXED : \d")
        self.assertIn("VERDICT: the receiver reached RTK FIXED", out)
        self.assertIn("clean: no underflows", out)
        self.assertIn("valid : yes", out)
        self.assertRegex(out, r"t=\S+ +fix=3D +carr=\w+ +band -/-")
        with open(os.path.join(self.tmp, "out", "one.csv")) as f:
            self.assertIn("lat_deg", f.readline())
        self.assertFalse(os.path.exists(self.env["CMFIX_LOCK"]))
        # The corrections must go out on the RF's clock.
        self.assertRegex(out, r"0 late, worst 0\.[0-2] s")
        # A second run with the same tag keeps the first one's files.
        rc, out = self.run_sh("40", "one", self.cap)
        self.assertIn("kept the previous one.csv", out)

    def test_rf_only_with_fixed_pads(self):
        self.make_capture(corrections=False)
        dev = self.device()
        rc, out = self.run_sh("manual", "rf", self.cap, "--rf-only",
                              CMFIX_GAINS="10,10")
        self.assertEqual(rc, 0, out)
        self.assertIn("navigated on the replayed signal", out)
        self.assertEqual((dev.got, self.levels()), (b"", []))

    def test_never_transmits_at_a_level_that_was_not_set(self):
        self.put_atten(db=0.0, stuck=True)
        self.device()
        rc, out = self.run_sh("40", "t", self.cap)
        self.assertEqual(rc, 1)
        self.assertIn("REFUSING to transmit", out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "out",
                                                     "t.rf.log")))

    def test_a_dead_receiver_is_its_own_status(self):
        self.device(silent=True)
        rc, out = self.run_sh("40", "t", self.cap)
        self.assertEqual(rc, 2, out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "out",
                                                     "t.rf.log")))


class TestRfFaults(Base):
    def test_failed_rf_is_not_a_measurement(self):
        self.device()
        self.make_capture(seconds=20)
        for fault, why in (({"late": True}, "missed its timed start"),
                           ({"stall": 1_000_000}, "accepted nothing")):
            with self.subTest(why):
                t0 = time.time()
                rc, out = self.run_sh("40", "t", self.cap,
                                      SIM_FAULTS=json.dumps({"B": fault}))
                self.assertEqual(rc, 1, out)
                self.assertIn(why, out)
                self.assertIn("THE RF REPLAY FAILED", out)
                self.assertNotIn("clean:", out)
                self.assertIn("valid : no, the RF replay failed", out)
                self.assertLess(time.time() - t0, 40)

    def test_underflow_inside_the_measurement(self):
        self.device()
        rc, out = self.run_sh("40", "t", self.cap, SIM_FAULTS=json.dumps(
            {"B": {"underflow": 1_500_000}}))
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"RADIO UNDERFLOW inside the measurement: L2 at "
                              r"t\+1\.\ds")
        self.assertIn("valid : no, radio underflow\n", out)
        self.assertNotIn("clean:", out)

    def test_python_without_uhd_fails_before_the_receiver_is_reset(self):
        rc, out = self.run_sh("40", "t", self.cap, PYTHONPATH="",
                              UHD_PYTHON="/usr/bin/false")
        self.assertEqual(rc, 1)
        self.assertIn("set UHD_PYTHON", out)
        self.assertEqual(self.levels(), [])


class TestLeftovers(Base):
    def test_stops_what_holds_this_hardware_and_nothing_else(self):
        self.device()
        code = "import time; time.sleep(60)"
        mine, theirs, recorder = (
            subprocess.Popen([sys.executable, "-c", code, *argv]) for argv in (
                ["b200_replay.py", "--load", "x", "--serials", self.serials],
                ["b200_replay.py", "--serials", "OTHER,RIG", "--load", "x"],
                ["b200_coherent.py", "record", "--serials", self.serials]))
        for p in (mine, theirs, recorder):
            self.addCleanup(p.wait)
            self.addCleanup(p.kill)
        threading.Thread(target=mine.wait, daemon=True).start()
        rc, out = self.run_sh("40", "t", self.cap)
        self.assertEqual(rc, 0, out)
        self.assertIn("stopping a leftover process", out)
        self.assertIsNotNone(mine.poll())
        self.assertIsNone(theirs.poll())
        self.assertIsNone(recorder.poll())


class TestLock(Base):
    def test_running_measurement_refuses_and_stale_lock_clears(self):
        lock = self.env["CMFIX_LOCK"]
        other = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "run_cmfix"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        with open(lock, "w") as f:
            f.write(str(other.pid))
        rc, out = self.run_sh("40", "t", self.cap)
        self.assertEqual(rc, 1)
        self.assertIn(f"another measurement is running (pid {other.pid})", out)
        self.assertTrue(os.path.exists(lock), "took someone else's lock away")
        # A live pid that is not a measurement: the number was reused.
        with open(lock, "w") as f:
            f.write(str(os.getpid()))
        self.put_atten(db=0.0, stuck=True)      # stops right after the lock
        rc, out = self.run_sh("40", "t", self.cap)
        self.assertIn("clearing a stale lock", out)
        self.assertFalse(os.path.exists(lock))


class TestInterrupt(Base):
    def start(self, *cmd):
        self.device()
        self.log = os.path.join(self.tmp, "log")
        with open(self.log, "w") as f:
            p = subprocess.Popen(["bash", *cmd], stdout=f, stderr=f,
                                 env=self.env, start_new_session=True,
                                 # as in a terminal, however the tests started
                                 preexec_fn=lambda: signal.signal(
                                     signal.SIGINT, signal.SIG_DFL))
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, 9))
        end = time.time() + 60
        while "t=" not in self.output():
            self.assertIsNone(p.poll(), self.output())
            self.assertLess(time.time(), end, self.output())
            time.sleep(0.2)
        return p

    def output(self):
        with open(self.log) as f:
            out = f.read()
        inner = os.path.join(self.tmp, "out")
        for n in sorted(os.listdir(inner)) if os.path.isdir(inner) else ():
            if n.endswith(".run.log"):
                with open(os.path.join(inner, n)) as f:
                    out += f.read()
        return out

    def ends(self, p, code):
        self.assertEqual(p.wait(timeout=30), code, self.output())
        left = subprocess.run(["pgrep", "-fl", re.escape(self.cap)],
                              capture_output=True, text=True).stdout
        self.assertEqual(left, "", "still running")
        self.assertFalse(os.path.exists(self.env["CMFIX_LOCK"]))

    def test_ctrl_c_ends_a_soak_with_its_report(self):
        p = self.start(os.path.join(HERE, "run_cmfix.sh"), "40", "t", self.cap,
                       "--soak")
        time.sleep(10)                          # past the first 4 s lap
        os.killpg(p.pid, signal.SIGINT)         # what a terminal does
        self.ends(p, 130)
        out = self.output()
        self.assertIn("per-lap summary", out)
        self.assertRegex(out, r"  1 +\d+ +\d+\.\d%")
        self.assertNotIn("RF REPLAY FAILED", out)

    def test_a_closed_terminal_keeps_the_results(self):
        self.make_capture(seconds=30)
        p = self.start(os.path.join(HERE, "run_cmfix.sh"), "40", "t", self.cap)
        os.killpg(p.pid, signal.SIGHUP)
        self.ends(p, 129)
        with open(os.path.join(self.tmp, "out", "t.csv")) as f:
            self.assertGreater(len(f.readlines()), 5)
        with open(os.path.join(self.tmp, "out", "t.corr.log")) as f:
            self.assertIn("VERDICT", f.read())

    def test_kill_stops_a_while_loop(self):
        run = os.path.join(HERE, "run_cmfix.sh")
        p = self.start("-c", f'while bash "{run}" 40 t "{self.cap}" --soak; '
                             f'do echo AGAIN; done; exit 7')
        subprocess.run(["pkill", "-TERM", "-f",
                        re.escape(f"{run} 40 t {self.cap}")], check=True)
        self.ends(p, 7)
        self.assertNotIn("AGAIN", self.output())

    def test_ctrl_c_ends_a_batch(self):
        self.make_capture(seconds=30)
        p = self.start(os.path.join(HERE, "repeat_cmfix.sh"), "-n", "3", "40",
                       "b", self.cap)
        os.killpg(p.pid, signal.SIGINT)
        self.ends(p, 130)
        self.assertNotIn("run 2/3", self.output())


class TestBatches(Base):
    def test_repeat(self):
        self.device()
        rc, out = self.sh("repeat_cmfix.sh", "-n", "2", "40", "b", self.cap)
        self.assertEqual(rc, 0, out)
        self.assertIn("2 of 2 run(s) completed", out)
        self.assertRegex(out, r"FIXED after 100\.0%   time to FIXED \d")
        self.assertIn("agrees within tolerance", out)

    def test_repeat_refusals(self):
        for args, why in ((("--soak",), "cannot be repeated"),
                          (("--duration", "300"), "REFUSING --duration 300"),
                          (("-n", "0"), "at least 1"),
                          (("--wirefmt", "x"), "sc16 or sc8")):
            rc, out = self.sh("repeat_cmfix.sh", "40", "b", self.cap, *args)
            self.assertEqual(rc, 1, out)
            self.assertIn(why, out)
        rc, out = self.sh("repeat_cmfix.sh", "40", "b", self.cap, "--rf-only",
                          "--dry-run", "-n", "2")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("--hold", out)

    def test_repeat_stops_at_a_dead_receiver(self):
        self.device(silent=True)
        rc, out = self.sh("repeat_cmfix.sh", "40", "b", self.cap)
        self.assertEqual(rc, 2, out)
        self.assertIn("0 of 5", out)

    def test_sweep_runs_from_the_weakest_signal(self):
        self.device()
        rc, out = self.sh("sweep_level.sh", "--settings", "28,31.5", "--reps",
                          "2", "--capture", self.cap)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.levels(), [31.5, 28, 31.5, 28])
        self.assertRegex(out, r"31\.5 +100\.0% +0\.0 +2")
        self.assertIn("31.5, 28 dB are within", out)

    def test_invalid_runs_are_left_out(self):
        self.device()
        self.make_capture(seconds=14)       # past the first look at the locks
        rc, out = self.sh("repeat_cmfix.sh", "-n", "1", "40", "b", self.cap,
                          SIM_FAULTS='{"A": {"unlock": true}}')
        self.assertEqual(rc, 4, out)
        self.assertRegex(out, r"NOT VALID: a radio lost its clock or LO lock")
        self.assertIn("1 of 1 run(s) completed", out)
        self.assertIn("left out, not valid: b-1", out)
        rc, out = self.sh("sweep_level.sh", "--settings", "31", "--reps", "1",
                          "--capture", self.cap,
                          SIM_FAULTS='{"A": {"underflow": 1500000}}')
        self.assertEqual(rc, 1, out)
        self.assertIn("31 dB run 1: radio underflow", out)
        self.assertNotIn("RESULT", out)

    def test_nothing_to_compare_is_not_agreement(self):
        self.device(fix_after=99)
        rc, out = self.sh("repeat_cmfix.sh", "-n", "1", "40", "b", self.cap)
        self.assertEqual(rc, 4, out)
        self.make_capture(corrections=False)
        rc, out = self.sh("repeat_cmfix.sh", "-n", "1", "40", "c", self.cap,
                          "--rf-only")
        self.assertEqual(rc, 0, out)

    def test_sweep_stops_at_a_failed_run(self):
        self.device()
        rc, out = self.sh("sweep_level.sh", "--settings", "31,28", "--capture",
                          self.cap, SIM_FAULTS='{"A": {"late": true}}')
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.levels(), [31])

    def summary(self, *rows):
        with open(os.path.join(HERE, "sweep_level.sh")) as f:
            code = f.read().split("<<'PY'\n")[1].split("\nPY\n")[0]
        path = os.path.join(self.tmp, "rows")
        with open(path, "w") as f:
            f.write("\n".join(rows) + "\n")
        r = subprocess.run([sys.executable, "-c", code, path],
                           capture_output=True, text=True)
        return r.stdout + r.stderr

    def test_sweep_summary(self):
        out = self.summary("69.5|1|100.0|124 s|ok", "69.5|2|25.0|95 s|NOT VALID: radio underflow",
                           "72|1|20.0|300 s|ok")
        self.assertRegex(out, r"69\.5 +100\.0% +0\.0 +1")
        self.assertIn("69.5 dB run 2: radio underflow", out)
        self.assertIn("RESULT: 69.5 dB", out)
        self.assertIn("no setting reached a fix",
                      self.summary("69.5|1|0.0|never|ok", "72|1|0.0|never|ok"))
        self.assertIn("nothing to rank", self.summary("60|1|9|9 s|NOT VALID: x"))


if __name__ == "__main__":
    unittest.main()
