#!/opt/local/bin/python3.10
"""
port_check.py — which B200 input is the antenna actually plugged into?

Measures the noise level on EVERY antenna port of EVERY unit at a fixed gain.
A powered active GNSS antenna delivers ~20 dB more noise than the SDR's own
front end, so the port carrying it stands out unmistakably. An unconnected
port reads the internal floor.

  python3 port_check.py --serials AAAA,BBBB --freq 1584.5e6 --rate 56e6

Run it with the antenna powered and connected the way you intend to record.
"""
import argparse
import sys
import time

import numpy as np

try:
    import uhd
except ImportError:
    sys.exit("UHD Python API required")

PORTS = ["RX2", "TX/RX"]
PROBE = 200_000
MIN_SPREAD_DB = 6.0      # a powered active antenna is ~20 dB over an open port


def levels(usrp, rx, gain, port):
    usrp.set_rx_antenna(port, 0)
    usrp.set_rx_gain(gain, 0)
    time.sleep(0.1)
    md = uhd.types.RXMetadata()
    buf = np.empty((1, PROBE), dtype=np.uint32)
    cmd = uhd.types.StreamCMD(uhd.types.StreamMode.num_done)
    cmd.num_samps = PROBE
    cmd.stream_now = True
    rx.issue_stream_cmd(cmd)
    first, total = None, 0
    while total < PROBE:
        n = rx.recv(buf, md, 1.0)
        if n <= 0:
            break
        if first is None:
            v = buf[0, :n].view(np.int16).astype(np.float32)
            rms = np.sqrt(np.mean(v * v))
            first = 20 * np.log10(max(rms, 1e-9) / 32767.0)
        total += n
    return first


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--serials", required=True)
    p.add_argument("--freq", type=float, default=1584.5e6)
    p.add_argument("--rate", type=float, default=56e6)
    p.add_argument("--gain", type=float, default=60.0,
                   help="fixed gain for the comparison (default 60)")
    a = p.parse_args()

    print(f"probing at {a.freq/1e6:g} MHz, {a.rate/1e6:g} Msps, gain {a.gain:g} dB\n")
    results = {}
    for serial in a.serials.split(","):
        u = uhd.usrp.MultiUSRP(f"serial={serial},master_clock_rate={a.rate:g}")
        u.set_rx_rate(a.rate, 0)
        u.set_rx_freq(uhd.types.TuneRequest(a.freq), 0)
        u.set_rx_bandwidth(a.rate, 0)
        sa = uhd.usrp.StreamArgs("sc16", "sc16")
        sa.channels = [0]
        rx = u.get_rx_stream(sa)
        for port in PORTS:
            lvl = levels(u, rx, a.gain, port)
            results[(serial, port)] = lvl
            print(f"  {serial}  {port:<6} -> RMS {lvl:6.1f} dBFS"
                  if lvl is not None else
                  f"  {serial}  {port:<6} -> no samples")
        del rx, u

    # Judge each radio on its own: one antenna feeds both through a splitter,
    # so a hot port on one says nothing about the cable to the other.
    print()
    missing = False
    for serial in a.serials.split(","):
        vals = {p: results[(serial, p)] for p in PORTS
                if results[(serial, p)] is not None}
        if len(vals) < len(PORTS):
            print(f"{serial}: no samples from {len(PORTS) - len(vals)} port(s) — "
                  f"check the device")
            missing = True
            continue
        hot = max(vals, key=vals.get)
        spread = vals[hot] - min(vals.values())
        if spread < MIN_SPREAD_DB:
            print(f"{serial}: NO ANTENNA — both ports within {spread:.1f} dB")
            missing = True
        else:
            print(f"{serial}: antenna on {hot} ({spread:.0f} dB hotter)"
                  + ("" if hot == "RX2" else
                     f" — move the cable to RX2, or record with --ant '{hot}'"))

    if missing:
        print("\nFor a radio with no antenna signal, check:\n"
              "  - the coax from the splitter to that radio (swap in a known cable)\n"
              "  - that the bias tee's RF path passes signal, not just DC\n"
              "  - that the splitter covers 1.2-1.6 GHz and no port is left open\n"
              "  - with a spectrum analyser, at the SMA that plugs into the radio")
        sys.exit(1)


if __name__ == "__main__":
    main()
