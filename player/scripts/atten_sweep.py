#!/usr/bin/env python3
"""
atten_sweep.py — find a starting attenuation for a new RF chain, in minutes.

Steps the attenuator from the weakest signal to the strongest while the RF
replay loops, and reads the receiver's front end (UBX-MON-RF) and its signals
(UBX-NAV-SIG) at each step:

  magI       amplitude at the converter, 255 is full scale. From 246 up on
             either band the converter is clipping. A receiver driven that hard
             can stop answering until its USB is replugged, so the sweep stops
             at the first clipping step and never goes past it.
  C/N0       rises with the level and then flattens. Past the knee more signal
             gains nothing and only brings clipping closer.
  locks      satellites with carrier lock. A fix needs them on both bands.

It suggests the weakest setting whose C/N0 is within 1 dB of the best on both
bands. That is a starting point, not a verdict: it does not measure whether a
fix holds. Confirm it with run_cmfix.sh, or rank a few settings around it with
sweep_level.sh.

Start the RF first, at maximum attenuation, and leave it looping:

  python3 rudat.py set 90
  python3 b200_replay.py --serials AAAA,BBBB --load <capture> \\
      --gains 89.75,89.75 --repeat 0
  python3 atten_sweep.py --port <serial port> --settings 60,55,50,45,40,35,30

The result holds for that TX gain and those pads and cables only.

It leaves sensor fusion off until the receiver's next power cycle.

u-blox receivers only. Requires: pip install pyubx2 pyserial hid.
"""

import argparse
import statistics
import subprocess
import sys
import time

try:
    import serial
    from pyubx2 import (UBXReader, UBXMessage, UBX_PROTOCOL, SET_LAYER_RAM,
                        TXN_NONE)
except ImportError as exc:
    sys.exit(f"{exc.name} required:  pip install pyubx2 pyserial")

import rudat
from stop_signals import raise_on_stop
from ublox_receiver import nav_sig

CLIP_MAGI = 246
KNEE_DB = 1.0
MIN_LOCKS = 4


def configure(ser, iface, on):
    """Turn the three messages this reads on or off, in RAM only."""
    if on:
        # Dead-reckoning receivers have hung about 15 s into a replay with
        # fusion on. A receiver without fusion rejects this and carries on.
        ser.write(UBXMessage.config_set(SET_LAYER_RAM, TXN_NONE,
                                        [("CFG_SFCORE_USE_SF", 0)]).serialize())
        time.sleep(0.05)
    for m in ("MON_RF", "NAV_SIG", "NAV_PVT"):
        ser.write(UBXMessage.config_set(
            SET_LAYER_RAM, TXN_NONE,
            [(f"CFG_MSGOUT_UBX_{m}_{iface}", int(on))]).serialize())
        time.sleep(0.05)


def sample(ser, seconds):
    """Read for `seconds`; per-band means, and how many messages arrived."""
    ubr = UBXReader(ser, protfilter=UBX_PROTOCOL)
    mag, cno, locks = {1: [], 2: []}, {1: [], 2: []}, {1: [], 2: []}
    seen, fix = 0, None
    t_end = time.time() + seconds
    while time.time() < t_end:
        try:
            _, m = ubr.read()
        except serial.SerialException:
            raise
        except Exception:                   # a frame cut in half
            continue
        if m is None:
            continue
        seen += 1
        if m.identity == "MON-RF":
            for b in (1, 2):
                v = getattr(m, f"magI_{b:02d}", None)
                if v is not None:
                    mag[b].append(v)
        elif m.identity == "NAV-PVT":
            fix = m.fixType
        elif m.identity == "NAV-SIG":
            sigs = nav_sig(m)
            for b in (1, 2):
                own = [s for s in sigs if (s.band == 2) == (b == 2)
                       and s.locked]
                cno[b] += [s.cno for s in own]
                locks[b].append(len({(s.gnss, s.sv) for s in own}))

    def mean(v):
        return statistics.mean(v) if v else None
    return {"seen": seen, "fix": fix,
            "mag": {b: mean(v) for b, v in mag.items()},
            "cno": {b: mean(v) for b, v in cno.items()},
            "locks": {b: mean(v) or 0.0 for b, v in locks.items()}}


def clipping(row):
    """The bands at or above the clipping threshold."""
    return [b for b in (1, 2)
            if row["mag"][b] is not None and row["mag"][b] >= CLIP_MAGI]


def suggest(rows):
    """The weakest setting on the C/N0 plateau of both bands, or None.

    rows run from the weakest signal to the strongest. Settings that clip, and
    ones without carrier lock on both bands, do not count.
    """
    ok = [r for r in rows if not clipping(r)
          and all(r["locks"][b] >= MIN_LOCKS and r["cno"][b] is not None
                  for b in (1, 2))]
    if not ok:
        return None
    best = {b: max(r["cno"][b] for r in ok) for b in (1, 2)}
    return next(r["db"] for r in ok
                if all(r["cno"][b] >= best[b] - KNEE_DB for b in (1, 2)))


def no_suggestion(rows):
    """Why no setting can be suggested, as lines to print."""
    if clipping(rows[-1]):
        lines = [f"The converter already clips at {rows[-1]['db']:g} dB, and no "
                 f"weaker setting had carrier lock on",
                 "both bands. Do NOT lower the attenuation."]
        if len(rows) == 1:
            return lines + ["Start from a higher setting. If there is none, "
                            "add fixed pads at the TX ports."]
        return lines + ["Check the coax and the pads of both legs."]
    if any(r["locks"][1] >= MIN_LOCKS for r in rows):
        return ["No setting had carrier lock on both bands. Check the L2 leg "
                "and that the receiver has",
                "its L2 signals enabled."]
    return ["The receiver answers but never tracked the signal. Check the "
            "coax, or continue to lower",
            "settings."]


def show(row):
    def f(v, spec):
        return "-".rjust(int(spec.split(".")[0])) if v is None \
            else format(v, spec + "f")
    print(f"{row['db']:6g}  {f(row['mag'][1], '5.0')} {f(row['mag'][2], '5.0')}"
          f"  {f(row['cno'][1], '6.1')} {f(row['cno'][2], '6.1')}"
          f"  {row['locks'][1]:5.1f} {row['locks'][2]:5.1f}"
          + ("  CLIPPING on band " + " and ".join(map(str, clipping(row)))
             if clipping(row) else ""), flush=True)


def sweep(ser, settings, settle, dwell, warmup):
    """Measure each setting, weakest signal first. Returns the rows.

    Raises RudatError when a level could not be set and RuntimeError when the
    receiver sends nothing.
    """
    rows, acquired = [], False
    print("    dB  magI1 magI2  C/N0 1 C/N0 2  lock1 lock2")
    for db in settings:
        rudat.set_level(db)
        time.sleep(settle)
        # What is buffered was measured at the previous setting.
        ser.reset_input_buffer()
        r = sample(ser, dwell)
        if not r["seen"]:
            raise RuntimeError(
                "the receiver sends nothing. Check --port and --iface; if they "
                "are right, unplug and replug its USB cable")
        # The first signal strong enough to track needs time to acquire, and
        # leaving too early would read as "too weak".
        t0 = time.time()
        while not acquired and not clipping(r) and r["locks"][1] >= 1 \
                and time.time() - t0 < warmup:
            if min(r["locks"].values()) >= MIN_LOCKS:
                acquired = True
                r = sample(ser, dwell)
                break
            r = sample(ser, dwell)
        r["db"] = db
        rows.append(r)
        show(r)
        if clipping(r):
            print("stopping: the next steps would only drive it harder")
            break
    return rows


def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", required=True, help="the receiver's serial port")
    p.add_argument("--baud", type=int, default=460800,
                   help="matters for a UART only; USB ignores it")
    p.add_argument("--iface", default="USB", choices=["USB", "UART1", "UART2"],
                   help="which of the receiver's own ports --port is wired to")
    p.add_argument("--settings", required=True, metavar="LIST",
                   help="attenuations in dB, comma separated; swept from the "
                        "highest down")
    p.add_argument("--settle", type=float, default=3.0, metavar="SECONDS",
                   help="wait after each change (default 3)")
    p.add_argument("--dwell", type=float, default=6.0, metavar="SECONDS",
                   help="measure for this long at each setting (default 6)")
    p.add_argument("--warmup", type=float, default=60.0, metavar="SECONDS",
                   help="extra time for the first setting with a signal to "
                        "acquire (default 60)")
    p.add_argument("--restore", type=float, metavar="DB",
                   help="attenuation to leave set (default: what it was)")
    a = p.parse_args()
    try:
        settings = sorted({float(x) for x in a.settings.split(",")},
                          reverse=True)
    except ValueError:
        p.error(f"--settings needs numbers separated by commas, got "
                f"{a.settings!r}")
    if subprocess.run(["pgrep", "-f", r"b200_replay\.py .*--serials"],
                      capture_output=True).returncode:
        sys.exit("the RF replay is not running on this computer. Start it "
                 "looping first, see --help")

    try:
        back = a.restore if a.restore is not None else rudat.get_level()
    except rudat.RudatError as exc:
        sys.exit(str(exc))
    try:
        ser = serial.Serial(a.port, a.baud, timeout=0.3, write_timeout=2.0)
    except serial.SerialException as exc:
        sys.exit(f"cannot open {a.port}: {exc}")
    rows, failed = [], None
    raise_on_stop()
    try:
        configure(ser, a.iface, True)
        rows = sweep(ser, settings, a.settle, a.dwell, a.warmup)
    except (rudat.RudatError, RuntimeError, serial.SerialException) as exc:
        failed = str(exc)
    except KeyboardInterrupt:
        failed = "interrupted"
    finally:
        # First, so a failure below cannot leave a strong level set.
        try:
            print(f"\nattenuator back at {rudat.set_level(back):g} dB")
        except rudat.RudatError as exc:
            print(f"\nCOULD NOT RESTORE THE ATTENUATOR to {back:g} dB: {exc}")
        try:
            configure(ser, a.iface, False)
        except serial.SerialException:
            pass
        ser.close()
    if failed:
        sys.exit(f"stopped: {failed}")

    db = suggest(rows)
    if db is None:
        print("\n".join(no_suggestion(rows)))
        return 1
    print(f"suggested start: {db:g} dB, the weakest setting within "
          f"{KNEE_DB:g} dB of the best C/N0 on both bands")
    if db == settings[-1] and len(rows) > 1:
        print("That is the lowest setting tried, so the knee may be lower "
              "still: continue downwards in small steps")
    print(f"confirm it:  ./run_cmfix.sh {db:g} confirm <capture> --hold 180 "
          f"--duration 600")
    return 0


if __name__ == "__main__":
    sys.exit(main())
