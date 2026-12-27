#!/opt/local/bin/python3.10
"""
b200_replay.py — PPS-coherent dual-USRP B200 GNSS playback

Transmits the L1 and L2 legs of one capture from two radios, both starting at
one device-time instant on the shared 10 MHz + 1PPS. Any start skew between the
legs is an inter-band range bias of c x skew, so two separate transmit
processes cannot do this: the receiver would show healthy signals and never
reach a fixed solution.

The radio bring-up (clock lock, 1PPS alignment and its retries) is the
recorder's own code, imported from recorder/scripts/b200_coherent.py.

  python3 b200_replay.py --serials AAAA,BBBB --load <capture> --gains 89.75,89.75

Order matters when a receiver also needs corrections: start
replay_corrections.py first, because it cold-starts the receiver and then waits
for the --stamp file this program writes. run_cmfix.sh does both in order.

Exit status: 0 when every sample went out on time, 1 when the replay failed or
the radios reported a fault, 130 when interrupted.

SAFETY: over coax only. Never connect an antenna to a TX port. Transmitting
GNSS signals over the air is illegal almost everywhere and jams real receivers.

Requires: UHD Python API, numpy.
"""

import argparse
import gc
import json
import os
import queue
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.normpath(
    os.path.join(HERE, "..", "..", "recorder", "scripts")))
try:
    import b200_coherent as radio  # noqa: E402
except ModuleNotFoundError as exc:
    if exc.name != "b200_coherent":
        raise
    sys.exit("b200_replay.py needs recorder/scripts/b200_coherent.py: keep the "
             "repository's recorder/ and player/ folders side by side")
import uhd  # noqa: E402

from stop_signals import raise_on_stop  # noqa: E402

LEG = radio.LEG
CHUNK = radio.CHUNK
# 1024 transmit frames is the measured maximum; 2048 aborts the process.
TX_ARGS = f",send_frame_size=16360,num_send_frames={radio.NFRAMES}"
MAX_TX_GAIN = 89.75
SENSOR_PERIOD_S = 10.0


class ReplayError(Exception):
    """The capture cannot be replayed. str() says why."""


def load_capture(path):
    """Everything the replay needs from a capture directory, checked.

    Both legs are played to the SHORTER one's length. Looping legs of unequal
    length would put them out of step from the first wrap on.
    """
    try:
        with open(os.path.join(path, "run.json")) as f:
            meta = json.load(f)
    except (OSError, ValueError) as exc:
        raise ReplayError(f"cannot read {path}/run.json: {exc}")
    legs = meta.get("legs") or []
    if len(legs) != 2:
        raise ReplayError(f"needs two legs (L1 and L2), run.json has {len(legs)}")
    fmt = meta.get("fmt")
    if fmt not in radio.FMTS:
        raise ReplayError(f"unknown sample format {fmt!r}")
    bps = radio.FMTS[fmt][1]
    files, samples = [], []
    for leg in legs:
        f = os.path.join(path, leg["file"])
        if not os.path.exists(f):
            raise ReplayError(f"missing leg file {f}")
        files.append(f)
        samples.append(os.path.getsize(f) // bps)
    offset = meta.get("measured_offset_ns")
    if offset is not None and abs(offset) > radio.MAX_LEG_OFFSET_NS:
        raise ReplayError(f"the legs were recorded {offset:.1f} ns apart "
                          f"({abs(offset) * 0.2998:.1f} m of range bias), and "
                          f"nothing at replay time can fix that")
    n = min(samples)
    if n == 0:
        raise ReplayError("a leg file is empty")
    return {"fmt": fmt, "files": files, "n": n, "file_samples": samples,
            "freqs": [leg["freq_hz"] for leg in legs],
            "rates": [leg["rate_sps"] for leg in legs],
            "mcr": meta.get("mcr") or legs[0]["rate_sps"],
            "status": meta.get("status"),
            "expected": [leg.get("samples") for leg in legs]}


def default_wirefmt(file_fmt, requested=None):
    """Wire format for a replay: what was asked for, else sc8 for an sc16 file.

    Measured on the same capture at the same level: sc16 on the wire at 56 Msps
    on both legs underflowed inside the measurement in 5 of 10 runs, and every
    one of those lost the fix; sc8 on the wire gave 5 of 5 clean. The RF level
    is the same, because UHD keeps the top 8 bits.
    """
    if requested:
        return requested
    return "sc8" if file_fmt == "sc16" else file_fmt


# ── streaming ────────────────────────────────────────────────────────────────
# A READER thread fills pre-allocated buffers from disk and a SENDER thread
# feeds the radio, with the buffer pool as the only bound. Reading and sending
# in one loop, as the stock tx_samples_from_file does, makes every disk read a
# transmit deadline.
#
# A missed deadline is worse here than in the recorder. An overflow loses
# samples the recorder can zero-fill in place. On an underflow the radio
# transmits nothing for a while and then CONTINUES, so that leg is late by the
# gap for the rest of the run and out of step with the other one.
def tx_reader(path, q, pool, np_dtype, n_pass, repeat, stop_evt, result, leg):
    """Fill pooled buffers with n_pass samples per pass; repeat 0 = forever."""
    radio.raise_qos()
    itemsize = np.dtype(np_dtype).itemsize
    passes = 0
    try:
        with open(path, "rb", buffering=0) as f:
            while not stop_evt.is_set() and not (repeat and passes >= repeat):
                f.seek(0)
                left = n_pass
                while left and not stop_evt.is_set():
                    try:
                        buf = pool.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    n = min(left, len(buf))
                    # readinto may return short, even mid-sample; keep filling.
                    # Moving on with a partial sample would shift every later
                    # one and swap I and Q.
                    mv = memoryview(buf).cast("B")[:n * itemsize]
                    filled = 0
                    while filled < len(mv):
                        k = f.readinto(mv[filled:])
                        if not k:
                            raise EOFError(f"{path} ended {left - filled // itemsize:,} "
                                           f"samples early")
                        filled += k
                    q.put((buf, n))
                    left -= n
                if not left:
                    passes += 1
                    result[f"{leg}_passes"] = passes
    except Exception as exc:
        result[f"{leg}_error"] = f"reader: {type(exc).__name__}: {exc}"
        stop_evt.set()
    finally:
        q.put(None)


def tx_sender(tx, q, pool, np_dtype, leg, t0, t_first_wall, stop_evt, result,
              max_stall=10.0):
    """Feed the radio from the queue; never touches the disk.

    send() reports how many samples it ACCEPTED, fewer than offered whenever
    the transport is full, so each chunk needs a resume loop: treating a short
    send as complete silently deletes the remainder. The radio consumes nothing
    until the timed start, so until then it is waiting and not stalled.
    """
    radio.raise_qos()
    md = uhd.types.TXMetadata()
    md.start_of_burst = True
    md.has_time_spec = True
    md.time_spec = uhd.types.TimeSpec(t0)
    sent = 0
    timeout = max(t_first_wall - time.time(), 0) + 1.0
    try:
        while not stop_evt.is_set():
            try:
                item = q.get(timeout=0.5)
            except queue.Empty:
                result[f"{leg}_starved"] = result.get(f"{leg}_starved", 0) + 1
                continue
            if item is None:
                break
            buf, n = item
            view = buf[:n].reshape(1, -1)
            off = 0
            progress = max(time.time(), t_first_wall)
            while off < n and not stop_evt.is_set():
                k = tx.send(view[:, off:], md, timeout)
                if k <= 0:
                    if time.time() - progress > max_stall:
                        raise TimeoutError(f"the radio accepted nothing for "
                                           f"{max_stall:.0f} s")
                    continue            # retry; dropping here loses signal
                progress = max(time.time(), t_first_wall)
                off += k
                sent += k
                result[f"{leg}_sent"] = sent
                md.start_of_burst = False
                md.has_time_spec = False     # only the first packet is timed
                timeout = 1.0
            pool.put(buf)
    except Exception as exc:
        result[f"{leg}_error"] = f"sender: {type(exc).__name__}: {exc}"
        stop_evt.set()
    finally:
        eob = uhd.types.TXMetadata()
        eob.end_of_burst = True
        try:
            tx.send(np.zeros((1, 0), dtype=np_dtype), eob, 1.0)
        except Exception:
            pass
        result[f"{leg}_sent"] = sent


def tx_async_monitor(streamer, leg, stop_evt, result, t_first_wall):
    """Drain one leg's async stream: the radio's OWN report of underflows.

    The host-side counters cannot see the radio running dry because USB did not
    deliver in time; this is the only true underflow measure.
    """
    radio.raise_qos()
    md = uhd.types.TXAsyncMetadata()
    while not stop_evt.is_set():
        try:
            if not streamer.recv_async_msg(md, 0.2):
                continue
        except Exception:
            time.sleep(0.2)
            continue
        # "tx_metadata_event_code.underflow" -> "underflow"; exact match, since
        # substring matching is unsafe ("seq_error_in_packet").
        name = str(getattr(md, "event_code", "")).rsplit(".", 1)[-1].lower()
        key = {"underflow": "underflow", "underflow_in_packet": "underflow",
               "seq_error": "seq_error", "seq_error_in_packet": "seq_error",
               "time_error": "time_error"}.get(name)
        if key is None:
            continue                     # burst_ack and friends are not faults
        result[f"{leg}_{key}"] = result.get(f"{leg}_{key}", 0) + 1
        at = result.setdefault(f"{leg}_{key}_at", [])
        if len(at) < 200:                # a bad run can emit thousands
            at.append(round(time.time() - t_first_wall, 3))


def radio_health(u):
    """ref_locked, TX lo_locked and AD936x temperature for one radio.

    None means "could not read", never "unlocked": a sensor this UHD build does
    not expose must not look like a fault.
    """
    h = {"ref": None, "lo": None, "temp": None}
    try:
        h["ref"] = u.get_mboard_sensor("ref_locked", 0).to_bool()
    except Exception:
        pass
    try:
        h["lo"] = u.get_tx_sensor("lo_locked", 0).to_bool()
    except Exception:
        pass
    for read in (lambda: u.get_tx_sensor("temp", 0),
                 lambda: u.get_rx_sensor("temp", 0)):
        try:
            h["temp"] = round(read().to_real(), 1)
            break
        except Exception:
            continue
    return h


def fmt_health(h):
    def lock(v):
        return "?" if v is None else ("ok" if v else "UNLOCKED")
    t = "?" if h["temp"] is None else f"{h['temp']:.1f}C"
    return f"ref {lock(h['ref'])} lo {lock(h['lo'])} {t}"


def write_stamp(path, stamp):
    """Write the stamp in one step, so a waiting reader never sees half of it."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(stamp, f, indent=2)
    os.replace(tmp, path)


def faults(result, n_total, interrupted):
    """What went wrong, as a list of sentences. Empty for a clean replay."""
    out = []
    for leg in LEG:
        if result.get(f"{leg}_error"):
            out.append(f"{leg} {result[f'{leg}_error']}")
        for key, what in (("time_error", "missed its timed start"),
                          ("underflow", "underflowed"),
                          ("seq_error", "had transmit sequence errors")):
            if result.get(f"{leg}_{key}"):
                out.append(f"{leg} {what} ({result[f'{leg}_{key}']} events)")
        if n_total and not interrupted and result.get(f"{leg}_sent", 0) < n_total:
            out.append(f"{leg} sent {result.get(f'{leg}_sent', 0):,} of "
                       f"{n_total:,} samples")
    return out


def replay(a):
    """Play one capture. Returns the process exit status."""
    cap = load_capture(a.load)
    rates, freqs, fmt = cap["rates"], cap["freqs"], cap["fmt"]
    radio.check_decimation(rates, cap["mcr"])
    gains = radio.parse_list(a.gains)
    if not all(0 <= g <= MAX_TX_GAIN for g in gains):
        raise ReplayError(f"--gains must be 0 to {MAX_TX_GAIN} dB, got {a.gains}")
    if a.repeat < 0 or a.lead <= 0 or a.queue_depth < 1:
        raise ReplayError("--repeat must be 0 or more, --lead and "
                          "--queue-depth positive")
    pass_s = cap["n"] / rates[0]
    print(f"[load] {a.load}: {fmt}, {pass_s:.1f} s, "
          f"L1 {freqs[0]/1e6:.1f} MHz + L2 {freqs[1]/1e6:.1f} MHz @ "
          f"{rates[0]/1e6:g} Msps")
    if cap["status"] not in ("complete", "fragment"):
        print(f"[load] WARNING: run.json says status {cap['status']!r}, not "
              f"'complete'")
    for leg, have, want in zip(LEG, cap["file_samples"], cap["expected"]):
        if want and have < want:
            print(f"[load] WARNING: {leg} holds {have:,} of {want:,} samples")
    if len(set(cap["file_samples"])) > 1:
        print("[load] WARNING: the legs differ in length; both stop at the "
              "shorter one")

    if a.stamp:
        # A stamp from an earlier run would align corrections to the wrong time.
        try:
            os.unlink(a.stamp)
        except FileNotFoundError:
            pass

    usrps, _ = radio.open_locked_aligned(a.serials, cap["mcr"],
                                         extra_args=TX_ARGS)
    for ch in range(2):
        u = usrps[ch]
        u.set_tx_rate(rates[ch], 0)
        if abs(u.get_tx_rate(0) - rates[ch]) > 1:
            raise ReplayError(f"{LEG[ch]}: asked for {rates[ch]/1e6:g} Msps, UHD "
                              f"set {u.get_tx_rate(0)/1e6:g}")
        u.set_tx_freq(uhd.types.TuneRequest(freqs[ch]), 0)
        u.set_tx_gain(gains[ch], 0)
        u.set_tx_bandwidth(rates[ch], 0)
        u.set_tx_antenna("TX/RX", 0)
        print(f"[cfg] {LEG[ch]}: TX {u.get_tx_freq(0)/1e6:.3f} MHz @ "
              f"{u.get_tx_rate(0)/1e6:.3f} Msps, gain {u.get_tx_gain(0):g} dB")
    radio.align_time(usrps)

    wirefmt = default_wirefmt(fmt, a.wirefmt)
    if wirefmt != fmt:
        print(f"[usb ] wire format {wirefmt} from an {fmt} file")
    streamers = []
    for ch in range(2):
        sa = uhd.usrp.StreamArgs(fmt, wirefmt)      # (file format, wire format)
        sa.channels = [0]
        streamers.append(usrps[ch].get_tx_stream(sa))

    np_dtype = radio.FMTS[fmt][0]
    stop_evt, mon_stop, result = threading.Event(), threading.Event(), {}
    readers, queues, pools = [], [], []
    for ch in range(2):
        q, pool = queue.Queue(), queue.Queue()      # the pool is the bound
        for _ in range(a.queue_depth):
            pool.put(np.empty(CHUNK, dtype=np_dtype))
        rd = threading.Thread(target=tx_reader,
                              args=(cap["files"][ch], q, pool, np_dtype,
                                    cap["n"], a.repeat, stop_evt, result,
                                    LEG[ch]), daemon=True)
        rd.start()
        readers.append(rd)
        queues.append(q)
        pools.append(pool)
    # Fill every buffer BEFORE choosing the start time. A cold disk or an
    # external SSD waking up can take longer than --lead, and a start instant
    # that has already passed leaves the legs unsynchronised.
    while any(rd.is_alive() and not pool.empty()
              for rd, pool in zip(readers, pools)):
        time.sleep(0.02)
    if stop_evt.is_set():
        for leg in LEG:
            if result.get(f"{leg}_error"):
                raise ReplayError(f"{leg} {result[f'{leg}_error']}")

    # Both legs start at ONE absolute device time on the shared PPS.
    utc_arm = datetime.now(timezone.utc)
    dev_t_at_arm = usrps[0].get_time_now(0).get_real_secs()
    t0 = dev_t_at_arm + a.lead
    utc_first = utc_arm + timedelta(seconds=a.lead)
    t_first_wall = utc_first.timestamp()
    monitors = [threading.Thread(target=tx_async_monitor,
                                 args=(streamers[ch], LEG[ch], mon_stop, result,
                                       t_first_wall), daemon=True)
                for ch in range(2)]
    senders = [threading.Thread(target=tx_sender,
                                args=(streamers[ch], queues[ch], pools[ch],
                                      np_dtype, LEG[ch], t0, t_first_wall,
                                      stop_evt, result), daemon=True)
               for ch in range(2)]
    gc.disable()                        # no collector pauses while streaming
    for th in monitors + senders:
        th.start()
    print(f"[arm] BOTH legs transmit at device t = {t0:.6f} s "
          f"(~{a.lead:.1f} s from now)")
    print(f"[arm] UTC of 1st sample: {utc_first.isoformat()}")
    if a.stamp:
        write_stamp(a.stamp, {"utc_first_sample": utc_first.isoformat(),
                              "pass_s": pass_s, "repeat": a.repeat,
                              "capture": os.path.abspath(a.load)})
        print(f"[arm] stamp written to {a.stamp}")

    last_sens, prev = 0.0, None
    seen_uf = {leg: 0 for leg in LEG}
    interrupted = False
    try:
        while any(th.is_alive() for th in senders):
            for _ in range(20):
                time.sleep(0.1)
                if stop_evt.is_set() or not any(t.is_alive() for t in senders):
                    break
            el = max(time.time() - t_first_wall, 0)
            print(f"\r[tx] t+{el:7.1f}s  sent L1 {result.get('L1_sent',0)/1e6:8.1f} Ms "
                  f"L2 {result.get('L2_sent',0)/1e6:8.1f} Ms  "
                  f"starved {result.get('L1_starved',0)}/{result.get('L2_starved',0)}  "
                  f"U {result.get('L1_underflow',0)}/{result.get('L2_underflow',0)}   ",
                  end="", flush=True)
            for leg in LEG:
                at = result.get(f"{leg}_underflow_at", [])
                while seen_uf[leg] < len(at):
                    seen_uf[leg] += 1
                    print(f"\n[tx] radio underflow {seen_uf[leg]} on {leg} at "
                          f"t+{at[seen_uf[leg] - 1]:.3f}s", flush=True)
            if any(result.get(f"{leg}_time_error") for leg in LEG):
                # The radio discards a burst whose start time has passed, so
                # nothing after this is a measurement.
                stop_evt.set()
                break
            # Radio health: only this process can ask, because the radios are
            # open exclusively here. A lost LO or reference lock
            # breaks carrier phase while C/N0 still looks normal.
            if el - last_sens >= SENSOR_PERIOD_S:
                last_sens = el
                now = [radio_health(u) for u in usrps]
                print("\n[sens] t+%7.1fs  %s" % (el, "  |  ".join(
                    f"{LEG[i]} {fmt_health(h)}" for i, h in enumerate(now))),
                      flush=True)
                for i, h in enumerate(now):
                    for k in ("ref", "lo"):
                        was = prev[i][k] if prev else True
                        if was is not False and h[k] is False:
                            print(f"[sens] WARNING: {LEG[i]} {k}_locked went "
                                  f"False at t+{el:.1f}s", flush=True)
                prev = now
    except KeyboardInterrupt:
        print("\n[tx] interrupted — stopping")
        interrupted = True
        stop_evt.set()
    finally:
        gc.enable()
        for th in senders + readers:
            th.join(timeout=5)
        time.sleep(0.3)                 # let the last async messages arrive
        mon_stop.set()
        for m in monitors:
            m.join(timeout=1)
    print(f"\n[tx] done: L1 {result.get('L1_sent',0):,} / "
          f"L2 {result.get('L2_sent',0):,} samples sent")
    bad = faults(result, cap["n"] * a.repeat, interrupted)
    for b in bad:
        print(f"[tx] FATAL: {b}")
    if bad:
        return 1
    print("[tx] clean: both legs on time, no underflows")
    return 130 if interrupted else 0


def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--serials", required=True, help="serialL1,serialL2")
    p.add_argument("--load", required=True,
                   help="capture directory holding run.json and both legs")
    p.add_argument("--gains", required=True,
                   help=f"TX gain in dB for L1,L2 (0 to {MAX_TX_GAIN}). The level "
                        f"at the receiver depends on this AND the attenuation "
                        f"after it, so keep it fixed once the level is set")
    p.add_argument("--wirefmt", choices=sorted(radio.FMTS),
                   help="format over USB (default: sc8 for an sc16 file). sc16 "
                        "on the wire underflows at 56 Msps on both legs")
    p.add_argument("--lead", type=float, default=3.0,
                   help="seconds from arming to the first sample (default 3)")
    p.add_argument("--repeat", type=int, default=1,
                   help="passes over the capture (0 = loop until Ctrl-C). Each "
                        "wrap is a jump back in time and position")
    p.add_argument("--stamp", help="write the UTC of the first transmitted "
                   "sample here, for replay_corrections.py --stamp")
    p.add_argument("--queue-depth", type=int, default=64, dest="queue_depth",
                   help="chunks read ahead of the radio per leg (default 64, "
                        "1.2 s at 56 Msps, 256 MiB at sc16)")
    a = p.parse_args()

    raise_on_stop()
    # Before the radios open, so UHD's own threads can inherit it if they do.
    print("[qos ] streaming threads at user-interactive QoS" if radio.raise_qos()
          else "[qos ] default QoS (B200_DEFAULT_QOS set, or not macOS)")
    try:
        sys.exit(replay(a))
    except ReplayError as exc:
        sys.exit(f"[tx] FATAL: {exc}")
    except KeyboardInterrupt:
        print("\n[tx] interrupted before the start")
        sys.exit(130)


if __name__ == "__main__":
    main()
