#!/usr/bin/env python3
"""rudat.py — control a Mini-Circuits RUDAT / RCDAT USB programmable attenuator.

The unit is a USB HID device: no driver, no serial port. This speaks to it with
64-byte HID reports, using the binary codes every firmware version supports.
Protocol: Mini-Circuits "Programming Manual, Programmable Attenuators", USB
section.

    python3 rudat.py info          model, serial number, firmware, setting
    python3 rudat.py get           print the attenuation in dB
    python3 rudat.py set 60        set it; exits non-zero if it did not take

The setting is not stored: units without power-up memory return to MAXIMUM
attenuation on every power cycle. That is the safe direction, and run_cmfix.sh
sets the level at the start of each run.

Requires: pip install hid, plus the hidapi library (macOS: brew install hidapi;
Debian/Ubuntu: apt install libhidapi-hidraw0).
"""

import argparse
import sys

VID = 0x20CE
PID = 0x0023
REPORT_LEN = 64

CODE_READ_ATT = 18
CODE_SET_ATT = 19
CODE_MODEL = 40
CODE_SERIAL = 41
CODE_FIRMWARE = 99

STEP_DB = 0.25

NOT_FOUND_HELP = """\
Cannot open the attenuator (USB vendor 0x20CE, product 0x0023). Check:
  1. it is plugged in;
  2. no virtual machine has claimed the USB device;
  3. macOS: your terminal has "Input Monitoring" permission in System
     Settings -> Privacy & Security. Linux: your user may open the hidraw
     device (a udev rule).
"""


class RudatError(Exception):
    """The attenuator is absent, held by another process, or refused a value."""


class Attenuator:
    """Works with either Python HID binding ('hid' or 'hidapi' on PyPI)."""

    def __init__(self):
        self._dev = None
        self._read = None
        self._write = None
        self._prefix = True  # send a leading report-ID byte of 0

    def open(self):
        try:
            import hid
        except ImportError as err:
            raise RudatError(f"the 'hid' module does not load ({err}). Install "
                             f"it with: pip install hid, plus the hidapi "
                             f"library") from err
        try:
            if hasattr(hid, "Device"):  # package 'hid' (ctypes binding)
                dev = hid.Device(VID, PID)
                self._read = lambda n, ms: bytes(dev.read(n, ms))
            else:                       # package 'hidapi' (cython binding)
                dev = hid.device()
                dev.open(VID, PID)
                self._read = lambda n, ms: bytes(dev.read(n, timeout_ms=ms))
            self._write = dev.write
        except Exception as err:        # the bindings raise different types
            raise RudatError(f"{NOT_FOUND_HELP}\nDetail: {err}") from err
        self._dev = dev

        # Some bindings take the first byte as a report ID and some do not.
        # Probe once with a harmless command, then keep the format that works.
        for prefix in (True, False):
            self._prefix = prefix
            try:
                if self._exchange(CODE_MODEL) is not None:
                    return
            except Exception:
                continue
        self.close()
        raise RudatError("the attenuator answers on neither report format")

    def close(self):
        if self._dev is not None:
            self._dev.close()
            self._dev = None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *_):
        self.close()

    def _exchange(self, code, payload=b""):
        """Send one 64-byte report. Return the reply bytes after byte 0."""
        buf = bytearray(REPORT_LEN)
        buf[0] = code
        buf[1:1 + len(payload)] = payload
        self._write(bytes([0]) + bytes(buf) if self._prefix else bytes(buf))
        reply = self._read(REPORT_LEN, 2000)
        if not reply or reply[0] != code:
            return None
        return reply[1:]

    def _require(self, code, payload=b""):
        try:
            reply = self._exchange(code, payload)
        except Exception as err:
            raise RudatError(f"lost the attenuator: {err}") from err
        if reply is None:
            raise RudatError(f"no answer to interrupt code {code}")
        return reply

    @staticmethod
    def _text(raw):
        end = raw.find(b"\x00")
        return raw[: end if end >= 0 else len(raw)].decode("ascii", "replace").strip()

    @property
    def model(self):
        return self._text(self._require(CODE_MODEL))

    @property
    def serial(self):
        return self._text(self._require(CODE_SERIAL))

    @property
    def firmware(self):
        """Firmware revision, for example 'A4': bytes 5 and 6 of the report."""
        return self._require(CODE_FIRMWARE)[4:6].decode("ascii", "replace")

    def max_attenuation(self):
        """Read the maximum from the model name: RUDAT-6000-90 -> 90."""
        try:
            return float(self.model.rsplit("-", 1)[1])
        except (IndexError, ValueError):
            return None

    def get_attenuation(self):
        raw = self._require(CODE_READ_ATT)
        return raw[0] + raw[1] / 4.0

    def set_attenuation(self, db):
        """Set db and confirm it by reading it back."""
        top = self.max_attenuation()
        if not 0 <= db <= (top if top is not None else 120):
            raise RudatError(f"{db:g} dB is outside this unit's range, 0 to "
                             f"{'its maximum' if top is None else f'{top:g}'} dB")
        steps = round(db / STEP_DB)
        if abs(db / STEP_DB - steps) > 1e-9:
            raise RudatError(f"{db:g} dB is not a multiple of {STEP_DB} dB")
        self._require(CODE_SET_ATT, bytes([steps // 4, steps % 4, 1]))
        got = self.get_attenuation()
        if abs(got - db) > 1e-9:
            raise RudatError(f"asked for {db:g} dB, the attenuator reports "
                             f"{got:g} dB")
        return got


def get_level():
    with Attenuator() as att:
        return att.get_attenuation()


def max_level():
    """The unit's maximum attenuation in dB, or None for an unknown model."""
    with Attenuator() as att:
        return att.max_attenuation()


def set_level(db):
    with Attenuator() as att:
        return att.set_attenuation(db)


def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info", help="model, serial number, firmware and setting")
    sub.add_parser("get", help="print the attenuation in dB")
    s = sub.add_parser("set", help="set the attenuation and confirm it")
    s.add_argument("value", type=float, help=f"dB, in {STEP_DB} dB steps")
    a = p.parse_args()
    try:
        if a.cmd == "get":
            print(f"{get_level():g}")
        elif a.cmd == "set":
            print(f"{set_level(a.value):g}")
        else:
            with Attenuator() as att:
                top = att.max_attenuation()
                print(f"Model            {att.model}")
                print(f"Serial number    {att.serial}")
                print(f"Firmware         {att.firmware}")
                if top is not None:
                    print(f"Range            0 to {top:g} dB in {STEP_DB} dB steps")
                print(f"Attenuation now  {att.get_attenuation():g} dB")
    except RudatError as err:
        sys.exit(str(err))


if __name__ == "__main__":
    main()
