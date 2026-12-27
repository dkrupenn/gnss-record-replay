#!/usr/bin/env python3
"""
ublox_receiver.py — the u-blox adapter: UBX control of the receiver, and the
RTK measurement from NAV-PVT, NAV-SIG and RXM-COR.

Not a CLI.
"""

import io
import sys
import time
from datetime import datetime, timedelta, timezone

import serial
try:
    from pyubx2 import (UBXReader, UBXMessage, ERR_IGNORE, UBX_PROTOCOL,
                        POLL, SET, SET_LAYER_BBR, SET_LAYER_RAM, TXN_NONE)
except ImportError:
    sys.exit("pyubx2 required:  pip install pyubx2")

from receivers import Correction, Epoch, Receiver, Signal

# CFG-*INPROT-* keys by detected log format. Without the matching one the
# receiver DISCARDS every correction byte silently -- the port accepts them,
# the parser never sees them, and the only symptom is a fix that never leaves
# 3D/none.
INPROT = {"SPARTN": "SPARTN", "RTCM3": "RTCM3X"}
# Which sigId values sit in the SECOND band, per constellation. Ambiguity
# resolution needs CARRIER PHASE on both bands; NAV-PVT's numSV counts
# satellites, not signals, so a receiver tracking 29 satellites on L1 ONLY
# looks identical to one tracking 29 on both bands.
#
# This MUST come from UBX-NAV-SIG, not UBX-NAV-SAT. NAV-SAT's repeated block
# is (gnssId, svId, cno, elev, azim, prRes, flags) -- there is NO sigId in it,
# because it is per-SATELLITE. Reading sigId from NAV-SAT silently yields None
# for every entry, which files everything under band 1 and reports "0 on band
# 2" whatever the radio is doing. NAV-SIG is the per-SIGNAL message and does
# carry sigId.
#   GPS(0): 3,4 = L2 CL/CM   | Galileo(2): 5,6 = E5bI/Q
#   BeiDou(3): 2,3 = B2I, 7 = B2a | QZSS(5): 4,5 = L2 CM/CL
#   GLONASS(6): 2 = L2 OF
BAND2_SIGIDS = {0: {3, 4}, 2: {5, 6}, 3: {2, 3, 7}, 5: {4, 5}, 6: {2}}
# NAV-SIG qualityInd: 0 no signal, 1 searching, 2 acquired, 3 unusable,
# 4 code locked, 5-7 code AND CARRIER locked. Only >=5 can contribute carrier
# phase, so only >=5 counts toward a fix.
CARRIER_LOCKED = 5
# NAV-SIG corrSource: 7 = SPARTN. Per-signal proof the corrections are being
# applied to that specific measurement, not merely parsed.
CORR_SPARTN = 7


def pvt_position(msg):
    """(lat_deg, lon_deg, height_m, hAcc_m, vAcc_m) from a NAV-PVT, or blanks.

    FIXED duty alone cannot tell a right fix from a wrong one: both read
    carrSoln=2 until the receiver's own validation rejects the bad one. On a
    static capture the truth is known -- a correct fix lands on the same point
    every run -- so position is what turns "it dropped to FLOAT" into "the
    first fix was 30 cm off and the receiver caught it".

    Ellipsoidal height, not hMSL: MSL goes through the receiver's own geoid
    model, so comparing on it mixes a model into the measurement.

    NAV-PVT carries lat/lon in 1e-7 degrees, about 1.1 cm of latitude, so
    per-epoch horizontal scatter below that is quantisation, not the receiver. That is fine for catching a wrong fix, a
    decimetre-scale jump; sub-centimetre work would need NAV-HPPOSLLH.
    pyubx2 returns lat/lon already scaled to degrees and the rest in mm.
    """
    fix = getattr(msg, "fixType", 0) or 0
    if fix < 2 or getattr(msg, "invalidLlh", 0):
        return (None,) * 5
    try:
        return (round(float(msg.lat), 9), round(float(msg.lon), 9),
                round(msg.height / 1000.0, 4), round(msg.hAcc / 1000.0, 4),
                round(msg.vAcc / 1000.0, 4))
    except (AttributeError, TypeError, ValueError):
        return (None,) * 5


def pvt_diagnostics(msg):
    """(iTOW ms, diffSoln, lastCorrectionAge) from a NAV-PVT.

    iTOW is the capture's own GPS time, decoded from the replayed signal, so it
    is identical across runs of one capture -- unlike t_s, which counts from
    when this process started and shifts by a second or two per run. With it,
    "every run drops at the same moment of the recording" (something in the
    capture) and "each run drops somewhere different" (receiver or rig state)
    can finally be told apart.

    lastCorrectionAge is u-blox's own bucketed age of the newest correction it
    has applied: 1 = <1 s, 2 = 1-2 s, 3 = 2-5 s, 4 = 5-10 s, 5 = 10-15 s and
    up; 0 = not available. SPARTN clock updates arrive every 5 s, so a bucket
    of 4 or more ahead of a reset says the corrections stalled.
    """
    return (getattr(msg, "iTOW", None),
            getattr(msg, "diffSoln", None),
            getattr(msg, "lastCorrectionAge", None))


def time_ok(msg):
    """1 when the receiver has resolved GPS time fully, else 0.

    A receiver can track 29 signals with carrier lock and still not navigate:
    it needs decoded time and ephemeris first. One run did exactly that for
    60 s after a cold start -- and because L2 acquisition is aided by the L1
    solution, band 2 then never came up either, which the band-2 gate reported
    as a phase-stability fault. This separates "no time yet" from the rest.
    """
    return int(bool(getattr(msg, "validTime", 0))
               and bool(getattr(msg, "fullyResolved", 0)))


def pvt_utc(msg):
    """UTC of a NAV-PVT, or None until the receiver has a valid date and time."""
    if not (getattr(msg, "validDate", 0) and getattr(msg, "validTime", 0)):
        return None
    try:
        return (datetime(msg.year, msg.month, msg.day, msg.hour, msg.min,
                         msg.second, tzinfo=timezone.utc)
                + timedelta(microseconds=msg.nano / 1000.0))
    except (AttributeError, TypeError, ValueError):
        return None


def nav_pvt(msg):
    """One NAV-PVT as an Epoch."""
    itow, diff, age = pvt_diagnostics(msg)
    return Epoch(fix=getattr(msg, "fixType", None),
                 carr=getattr(msg, "carrSoln", None),
                 num_sv=getattr(msg, "numSV", None), utc=pvt_utc(msg),
                 position=pvt_position(msg), itow=itow, diff_soln=diff,
                 corr_age=age, time_ok=time_ok(msg),
                 fix_ok=getattr(msg, "gnssFixOk", None))


def nav_sig(msg):
    """One NAV-SIG as [Signal, ...]."""
    sigs = []
    for i in range(1, getattr(msg, "numSigs", 0) + 1):
        gn = getattr(msg, f"gnssId_{i:02d}", None)
        sv = getattr(msg, f"svId_{i:02d}", None)
        sg = getattr(msg, f"sigId_{i:02d}", None)
        if sv is None:
            continue
        q = getattr(msg, f"qualityInd_{i:02d}", 0) or 0
        cs = getattr(msg, f"corrSource_{i:02d}", 0) or 0
        sigs.append(Signal(gn, sv, sg,
                           2 if sg in BAND2_SIGIDS.get(gn, set()) else 1,
                           getattr(msg, f"cno_{i:02d}", 0) or 0,
                           q >= CARRIER_LOCKED, cs == CORR_SPARTN))
    return sigs


def rxm_cor(msg):
    """One RXM-COR as a Correction."""
    # msgUsed: 0=unknown, 1=not used, 2=used. "not used" with a healthy count
    # is the interesting failure -- it means the bytes parse but the receiver
    # rejects them, which points at the epoch (alignment) rather than the
    # plumbing. errStatus: 1=error-free, 2=erroneous.
    # msgEncrypted says from the RECEIVER side whether this stream needs keys.
    return Correction(used={2: True, 1: False}.get(getattr(msg, "msgUsed", 0)),
                      error=getattr(msg, "errStatus", 0) == 2,
                      encrypted=getattr(msg, "msgEncrypted", 0) == 2,
                      decrypted=getattr(msg, "msgDecrypted", 0) == 2,
                      protocol=str(getattr(msg, "protocol", "?")),
                      msg_type=getattr(msg, "msgType", None))


def drain(ser, limit=1.0):
    """Discard what is queued. Bounded: a receiver that never pauses, such as
    one navigating at 10 Hz, would otherwise keep this reading forever."""
    t_end = time.time() + limit
    while time.time() < t_end and ser.read(4096):
        pass


def valset_reply(raw):
    """True for an ACK of a CFG-VALSET in raw, False for a NAK, else None."""
    if b"\xb5\x62\x05\x01\x02\x00\x06\x8a" in raw:
        return True
    if b"\xb5\x62\x05\x00\x02\x00\x06\x8a" in raw:
        return False
    return None


def configure(ser, fmt, iface="USB", fusion_off=True):
    """Enable the correction input protocol and the messages we measure with.

    fmt None means no corrections will be sent. False when the receiver
    rejected the correction input protocol: every correction byte would then
    be discarded without an error.
    """
    cfg = [
           # Kill the NMEA flood. The receiver emits GSA/GSV/RMC/VTG by
           # default, ~2.9 kB/s with 40 satellites, none of which this tool
           # uses. On USB a host that falls behind can stall the receiver's
           # comms task: observed as a receiver that went silent 30 s into a
           # run and recovered on its own once the load stopped.
           (f"CFG_{iface}OUTPROT_NMEA", 0),
           (f"CFG_{iface}OUTPROT_UBX", 1),
           (f"CFG_MSGOUT_UBX_NAV_PVT_{iface}", 1),
           # NAV-SIG, not NAV-SAT: only the per-signal message carries sigId
           # and qualityInd, which is what distinguishes carrier lock on two
           # bands (can fix) from code lock on one (can only float).
           # NAV-SIG is ~16 B per signal, so ~1 kB at 60 signals. Band counts
           # do not need 1 Hz; every 5th epoch is plenty and cuts the load 5x.
           (f"CFG_MSGOUT_UBX_NAV_SIG_{iface}", 5),
           # RXM-COR reports each correction message the receiver actually
           # ingested, with protocol and used/unused status. It is the only
           # direct evidence that the bytes are being consumed rather than
           # dropped -- a fix that stays at 3D/none looks identical either way.
           (f"CFG_MSGOUT_UBX_RXM_COR_{iface}", 1),
           # Explicitly OFF, not merely "not enabled". A repeatable test cannot
           # inherit whatever a previous session left running.
           (f"CFG_MSGOUT_UBX_NAV_SAT_{iface}", 0),
           (f"CFG_MSGOUT_UBX_ESF_STATUS_{iface}", 0)]
    # Two settings gate RTK outright and neither is guaranteed by default.
    #
    # CFG-NAVHPG-DGNSSMODE: 2 = RTK float only, 3 = RTK fixed allowed. At 2 the
    # receiver CANNOT report carrSoln=FIXED however good the corrections are.
    #
    # CFG-NAVSPG-DYNMODEL: 4 = automotive, which suits a vehicle drive and a
    # static capture alike. A receiver left in stationary (2) contradicts the
    # replayed motion and the filter fights the solution.
    cfg.append(("CFG_NAVHPG_DGNSSMODE", 3))
    cfg.append(("CFG_NAVSPG_DYNMODEL", 4))
    inprot = None
    if fmt is not None:
        if fmt not in INPROT:
            print(f"[cfg ] unknown correction format {fmt!r}: cannot enable "
                  f"its input protocol")
            return False
        inprot = f"CFG_{iface}INPROT_{INPROT[fmt]}"
        cfg.append((inprot, 1))
    if fusion_off:
        # The IMU says stationary while the RF says driving. With fusion on,
        # the filter is measuring that contradiction.
        cfg.append(("CFG_SFCORE_USE_SF", 0))
    # Count ACKs, not writes: a rejected setting looks identical to a working
    # one unless the reply is read.
    ok, nak, silent = [], [], []
    for key, val in cfg:
        drain(ser)
        ser.write(UBXMessage.config_set(SET_LAYER_RAM, TXN_NONE,
                                        [(key, val)]).serialize())
        raw, t0 = b"", time.time()
        while time.time() - t0 < 1.0 and valset_reply(raw) is None:
            raw += ser.read(512)
        {True: ok, False: nak, None: silent}[valset_reply(raw)].append(key)
    short = [k.replace("CFG_MSGOUT_UBX_", "").replace(f"_{iface}", "")
             for k in ok]
    print(f"[cfg ] applied {len(ok)}/{len(cfg)}: {', '.join(short)}")
    if nak:
        print(f"[cfg ] REJECTED — this receiver does not have: "
              f"{', '.join(nak)}")
    if silent:
        print(f"[cfg ] NO REPLY, may not be in effect: {', '.join(silent)}")
    if inprot in nak:
        print(f"[cfg ] the receiver cannot take {fmt} on this port. On a "
              f"ZED-F9R, SPARTN needs")
        print("[cfg ] firmware HPS 1.30 or later")
        return False
    return True


AUDIT_KEYS = [("CFG_NAVHPG_DGNSSMODE", {2: "RTK FLOAT ONLY — cannot fix!",
                                        3: "RTK fixed allowed"}),
              ("CFG_NAVSPG_DYNMODEL", {0: "portable", 2: "STATIONARY — wrong "
                                       "for a drive recording", 3: "pedestrian",
                                       4: "automotive", 5: "sea"}),
              ("CFG_NAVSPG_INFIL_MINCNO", None),
              ("CFG_NAVSPG_INFIL_MINELEV", None),
              ("CFG_SFCORE_USE_SF", {0: "fusion off (correct for replay)",
                                     1: "FUSION ON — IMU contradicts the "
                                        "replayed motion"})]


def audit_settings(ser):
    """Read back the settings that actually gate RTK, one key per poll.

    One unsupported key NAKs an entire multi-key CFG-VALGET, so a batch poll
    returns nothing useful. Poll individually and tolerate misses.
    """
    print("[audit] settings that gate RTK:")
    for key, meaning in AUDIT_KEYS:
        try:
            drain(ser)
            ser.write(UBXMessage.config_poll(0, 0, [key]).serialize())
        except Exception as exc:
            print(f"[audit]   {key}: poll failed ({exc})")
            continue
        raw = b""
        t0 = time.time()
        while time.time() - t0 < 0.8:
            raw += ser.read(1024)
        # UBXReader, NOT UBXMessage.parse(): CFG-VALGET carries a variable
        # key/value payload that parse() cannot decode.
        val = None
        try:
            ubr = UBXReader(io.BytesIO(raw), protfilter=UBX_PROTOCOL)
            while True:
                _, m = ubr.read()
                if m is None:
                    break
                if hasattr(m, key):
                    val = getattr(m, key)
        except Exception:
            pass
        note = ""
        if meaning and val in meaning:
            note = f"  <- {meaning[val]}"
        print(f"[audit]   {key:28s} = "
              f"{'(no answer)' if val is None else val}{note}")


def check_alive(ser, timeout=3.0):
    """Confirm the receiver is responsive before committing to a 10 min run.

    A poll is the right probe, not a wait for periodic output: periodic
    messages depend on CFG-MSGOUT, but MON-VER is answered by the comms layer
    regardless of configuration. Silence to a poll means the firmware itself
    is unresponsive, which no amount of reconfiguring will fix -- it needs a
    physical power cycle.
    """
    try:
        ser.reset_input_buffer()
        ser.write(UBXMessage("MON", "MON-VER", POLL).serialize())
    except Exception as exc:
        return False, f"cannot write to the port: {exc}"
    # Do NOT gate on in_waiting: on macOS it reports 0 while a blocking read
    # returns data immediately. Measured directly -- in_waiting=0 followed by
    # read(64) returning 64 bytes in 0.00 s. Gating on it makes a healthy
    # receiver look dead.
    t0 = time.time()
    got = 0
    while time.time() - t0 < timeout:
        try:
            data = ser.read(256)
        except Exception as exc:
            return False, str(exc)
        got += len(data)
        if got >= 8:
            return True, f"{got} bytes to a MON-VER poll"
    return False, "no response to a MON-VER poll"


def disable_fusion_persistently(ser):
    """Switch sensor fusion off in RAM *and* BBR, before any reset.

    On a dead-reckoning receiver such as the ZED-F9R, fusion compares GNSS
    velocity against the IMU. Here the replayed RF says the vehicle is driving
    while the IMU sits still on a desk, and receivers have hung about 15 s
    after RF start, when fusion initialises.

    RAM alone is not enough: a reset clears it, and the receiver would boot
    with fusion on again. BBR survives the reset. Nothing goes to flash, but on
    a board with a backup battery the setting outlives a power cycle.
    """
    try:
        ser.write(UBXMessage.config_set(
            SET_LAYER_RAM | SET_LAYER_BBR, TXN_NONE,
            [("CFG_SFCORE_USE_SF", 0)]).serialize())
        time.sleep(0.2)
        print("[fuse] sensor fusion off in RAM+BBR. A board with a backup "
              "battery keeps it off:")
        print("[fuse] turn CFG-SFCORE-USE_SF back on before using it in a "
              "vehicle")
        return True
    except Exception as exc:
        print(f"[fuse] could not disable fusion: {type(exc).__name__}: {exc}")
        return False


def quiet_output(ser, iface="USB"):
    """Stop the receiver emitting before we stop reading it.

    configure() TURNS ON periodic UBX output. Closing the port with it still
    running leaves the receiver filling a USB endpoint nobody drains, and it
    has been found dead by the next run. Whatever we enabled, we disable.
    """
    keys = [f"CFG_MSGOUT_UBX_NAV_PVT_{iface}",
            f"CFG_MSGOUT_UBX_NAV_SIG_{iface}",
            f"CFG_MSGOUT_UBX_RXM_COR_{iface}"]
    ok = 0
    for k in keys:
        try:
            ser.write(UBXMessage.config_set(SET_LAYER_RAM, TXN_NONE,
                                            [(k, 0)]).serialize())
            time.sleep(0.05)
            ok += 1
        except Exception:
            pass
    # Drain whatever was already queued so the endpoint is empty on close.
    try:
        drain(ser)
    except Exception:
        pass
    print(f"[quiet] disabled {ok}/{len(keys)} periodic messages and drained "
          f"the port (config is RAM-layer; a power cycle restores defaults)")


# CFG-RST navBbrMask for a cold start: every BBR section the receiver defines,
# 0x81FF. Named bit by bit because pyubx2 builds this field from the named
# bits and silently drops a whole-mask keyword: navBbrMask=0xFFFF went out as
# 0x0000, a hot start that cleared nothing.
COLD_START_BITS = {"eph": 1, "alm": 1, "health": 1, "klob": 1, "pos": 1,
                   "clkd": 1, "osc": 1, "utc": 1, "rtc": 1, "aop": 1}


def cold_start(ser, port, baud, wait=35.0):
    """Force every fix to come from the replayed signal, not stored state.

    Without it a receiver keeps its clock and begins each run minutes to an
    hour ahead of the signal it hears. It usually resynchronises, in anything
    from 13 to 112 s, and once never did: 25-29 signals tracked for 820 s with
    no position.

    Returns a FRESH serial object. A USB receiver can re-enumerate across a
    CFG-RST, and macOS keeps the device node, so writes to the old handle
    appear to succeed and reads return nothing. Close and reopen.
    """
    print("[rst ] cold start (clearing time, ephemeris, almanac, position)")
    try:
        ser.write(UBXMessage("CFG", "CFG-RST", SET, resetMode=0x02,
                             **COLD_START_BITS).serialize())
        ser.flush()
    except Exception as exc:
        # Carrying on would score a warm start as a cold one.
        sys.exit(f"[rst ] FAILED: {type(exc).__name__}: {exc}")
    try:
        ser.close()
    except Exception:
        pass
    print(f"[rst ] port closed; waiting {wait:.0f}s for the device to "
          f"re-enumerate")
    time.sleep(wait)
    last = None
    for attempt in range(10):
        try:
            fresh = serial.Serial(port, baud, timeout=0.3, write_timeout=2.0)
            fresh.reset_input_buffer()
            print(f"[rst ] reopened {port}")
            return fresh
        except Exception as exc:
            last = exc
            time.sleep(2.0)
    sys.exit(f"[rst ] could not reopen {port} after the reset: {last}\n"
             f"       The receiver may need a physical USB power cycle.")


class UbloxReceiver(Receiver):
    """A u-blox receiver over UBX: full control and per-signal measurement."""

    name = "ublox"
    carrier_lock = True
    corrections = True
    alive_test = "answers a MON-VER poll"

    def __init__(self, port, baud, fusion_off=True, **_options):
        super().__init__(port, baud)
        self.fusion_off = fusion_off
        self.iface = "USB"

    def alive(self):
        return check_alive(self.ser)

    def prepare(self):
        if self.fusion_off:
            disable_fusion_persistently(self.ser)

    def cold_start(self):
        self.ser = cold_start(self.ser, self.port, self.baud)
        return True

    def configure(self, fmt, iface):
        self.iface = iface
        return configure(self.ser, fmt, iface, fusion_off=self.fusion_off)

    def audit(self):
        time.sleep(0.5)
        audit_settings(self.ser)

    def read(self, stop_evt):
        # UBX only: constructing NMEA objects for messages we discard is pure
        # parser load on the thread that must keep the port drained.
        ubr = UBXReader(self.ser, protfilter=UBX_PROTOCOL,
                        quitonerror=ERR_IGNORE)
        while not stop_evt.is_set():
            try:
                _, msg = ubr.read()
            except serial.SerialException:
                time.sleep(0.2)         # unplugged: silence ends the run
                continue
            except Exception:
                continue
            if msg is None:
                continue
            ident = getattr(msg, "identity", "")
            if ident == "NAV-SIG":
                yield "signals", nav_sig(msg)
            elif ident == "NAV-PVT":
                yield "epoch", nav_pvt(msg)
            elif ident == "RXM-COR":
                yield "correction", rxm_cor(msg)
            else:
                yield None, None

    def probe(self):
        direct, _ = super().probe()
        try:
            self.ser.write(UBXMessage("MON", "MON-VER", POLL).serialize())
            t_probe = time.time()
            while time.time() - t_probe < 2.0 and len(direct) < 8:
                direct += self.ser.read(256)
        except Exception:
            pass
        return direct, "direct port read + MON-VER poll"

    def quiet(self):
        quiet_output(self.ser, self.iface)
