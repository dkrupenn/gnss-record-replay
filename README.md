# gps-recorder-player

**Record real GNSS sky with two low-cost USRP B200 radios, L1 and L2 together with the live correction stream, and play it back into a receiver on the bench.**

Drive a route once and keep the recording. A receiver can then be tested against identical conditions as many times as you like, so a firmware A/B test compares two runs on the same recording, not two drives on different days.

| Folder | What it does | State |
|---|---|---|
| [`recorder/`](recorder/README.md) | Records L1 and L2 to disk, with the correction stream | Works on one rig |
| [`player/`](player/README.md) | Sends a recording back into a receiver over coax, and scores the receiver | Works on one rig |

| Recorder | Player |
|---|---|
| [![The recorder](recorder/photos/small/IMG_2699.jpg)](recorder/README.md#photos) | [![The player](player/photos/small/IMG_2708.jpg)](player/README.md#photos) |

**Start with the [recorder guide](recorder/README.md):** how it works, what to buy, how to wire it, and how to make and check a capture. Then play it back with the [player](player/README.md).

> **Status: works on one rig.** Two B200-class radios on macOS (Apple Silicon) with MacPorts UHD. A static capture replayed into a u-blox ZED-F9R gave a centimetre-level RTK FIXED solution. The published scripts reached it in 61–75 s in five runs out of five, and held it for the 60 s each run was scored. An earlier version held it through a full 30-minute replay. **Linux: untested.**

## Sample captures

Two pieces of one real drive capture are attached to the [v0.1.0 release](https://github.com/dkrupenn/gps-recorder-player/releases/tag/v0.1.0). Both were recorded from a car at highway speed on 10 September 2026, with both legs at 56 Msps, converted to sc8.

| Sample | Download | Unpacked | GPS satellites |
|---|---|---|---|
| `sample_60s` | 6.0 GB, four parts | 13.4 GB | 9 |
| `sample_300s` | 31.1 GB, 16 parts | 67.2 GB | 9 |

The 1-minute sample is enough to try `iq_check.py` without any hardware. The 5-minute one contains the same minute and is the better one to [play back](player/README.md). A cold ZED-F9R needed about 30 s to reach a position from either, which leaves the short one only half a minute of navigation.

GitHub limits the size of each file, so the samples come in parts. Download all parts of one sample, then join and unpack them in one step. With the [GitHub CLI](https://cli.github.com):

```bash
gh release download v0.1.0 --repo dkrupenn/gps-recorder-player --pattern 'sample_60s*'
```

```bash
cat sample_60s.tar.gz.part-* | tar xzf -
```

```bash
python3 recorder/scripts/iq_check.py --load sample_60s --acquire
```

`SHA256SUMS.txt` in the release has the checksums of the downloads.

Expect the verdict `PASS WITH WARNINGS`. The warnings are about narrow spurs on the L2 leg: harmonics of the 10 MHz reference at 1200 and 1210 MHz, which raise the noise on Galileo E5b by an estimated 1–3 dB, and one weak unidentified spur near 1202 MHz.

The samples have no correction stream: correction providers' terms usually forbid redistributing their data.

## Legal

Receiving and recording GNSS signals is legal in most places. Correction streams are another matter: many providers' terms forbid redistributing their data, so read yours before publishing a `corrections.jsonl`.

A recording also reveals where it was made: anyone can compute the antenna's position from the samples.

**Never transmit a recording over the air.** Re-radiating GNSS signals, even at low power, can disrupt every receiver nearby, aircraft included, and is illegal almost everywhere. Use the player **over coax only**.

## Roadmap

- [x] [Recorder](recorder/README.md): coherent dual-band capture, correction logging, capture QC
- [x] [Player](player/README.md) scripts: coherent playback, programmable attenuator, time-aligned correction replay, receiver scoring
- [x] Player [parts list](player/docs/bom.md), [wiring and diagrams](player/docs/hardware.md)
- [x] Tests on real radios
- [ ] L5/E5a band (needs a third radio)
- [ ] Linux test reports

## License

Copyright 2026 Denis Krupennikov. Licensed under the [Apache License, Version 2.0](LICENSE).
