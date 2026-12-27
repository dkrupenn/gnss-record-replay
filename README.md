# gnss-record-replay

**Record real GNSS sky with two low-cost USRP B200 radios, L1 and L2 together with the live correction stream, and play it back into a receiver on the bench.**

Drive a route once and keep the recording. A receiver can then be tested against identical conditions as many times as you like, so a firmware A/B test compares two runs on the same recording, not two drives on different days.

| Folder | What it does | State |
|---|---|---|
| [`recorder/`](recorder/README.md) | Records L1 and L2 to disk, with the correction stream | Works on one rig |
| [`player/`](player/README.md) | Sends a recording back into a receiver over coax, and scores the receiver | Scripts ready, hardware re-test pending. Parts list and wiring to follow |

**Start with the [recorder guide](recorder/README.md):** how it works, what to buy, how to wire it, and how to make and check a capture. Then play it back with the [player](player/README.md).

> **Status: works on one rig.** Two B200-class radios on macOS (Apple Silicon) with MacPorts UHD. A 30-minute static capture, replayed later, gave a centimetre-level RTK FIXED solution that held 100% of the time from the first fix on. **Linux: untested.**
>
> **Hardware re-test pending.** The recorder's 1PPS check, start sequence and correction client, and all of the player's scripts, were reworked after that. The reworked code passes its tests against simulated radios but has not yet run on real ones.

## Sample captures

Two pieces of one real drive capture are attached to the [v0.1.0 release](https://github.com/dkrupenn/gnss-record-replay/releases/tag/v0.1.0). Both were recorded from a car at highway speed on 10 September 2026, with both legs at 56 Msps, converted to sc8.

| Sample | Download | Unpacked | GPS satellites |
|---|---|---|---|
| `sample_10s` | 1.0 GB, one file | 2.2 GB | 10 |
| `sample_60s` | 6.0 GB, four parts | 13.4 GB | 9 |

The 10-second sample is enough to try `iq_check.py` without any hardware:

```bash
curl -LO https://github.com/dkrupenn/gnss-record-replay/releases/download/v0.1.0/sample_10s.tar.gz
```

```bash
tar xzf sample_10s.tar.gz
```

```bash
python3 recorder/scripts/iq_check.py --load sample_10s --acquire
```

GitHub limits the size of each file, so the 1-minute sample comes in parts. Download all four, then join and unpack them in one step:

```bash
cat sample_60s.tar.gz.part-* | tar xzf -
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
- [ ] Player parts list, wiring and diagrams
- [ ] Re-test both on real radios
- [ ] L5/E5a band (needs a third radio)
- [ ] Linux test reports

## License

Copyright 2026 Denis Krupennikov. Licensed under the [Apache License, Version 2.0](LICENSE).
