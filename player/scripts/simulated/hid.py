"""A stand-in for the hid module: one RUDAT-6000-90 attenuator.

Its state lives in the JSON file named by SIM_ATTEN, so that it outlives a
process: {"db": 90.0, "stuck": false, "log": []}. Without that file no
attenuator is plugged in. "stuck" acknowledges a new level but ignores it.
"""

import json
import os


class Device:
    def __init__(self, vid, pid):
        self.path = os.environ.get("SIM_ATTEN", "")
        if not os.path.exists(self.path):
            raise OSError("unable to open device")
        self.reply = b""

    def _state(self):
        with open(self.path) as f:
            return json.load(f)

    def write(self, data):
        assert len(data) == 65 and data[0] == 0, "report ID, then 64 bytes"
        code, st = data[1], self._state()
        out = b""
        if code == 40:
            out = b"RUDAT-6000-90"
        elif code == 41:
            out = b"0000000000"
        elif code == 99:
            out = b"\0\0\0\0A4"
        elif code == 18:
            q = round(st["db"] * 4)
            out = bytes([q // 4, q % 4])
        elif code == 19:
            st.setdefault("log", []).append(data[2] + data[3] / 4)
            if not st.get("stuck"):
                st["db"] = st["log"][-1]
            with open(self.path, "w") as f:
                json.dump(st, f)
            out = b"\1"
        self.reply = (bytes([code]) + out).ljust(64, b"\0")
        return len(data)

    def read(self, n, timeout=None):
        r, self.reply = self.reply, b""
        return r[:n]

    def close(self):
        pass
