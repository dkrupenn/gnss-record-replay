# gnss-record-replay

**Record real GNSS sky with two low-cost USRP B200 radios: L1 and L2 together, plus the correction stream that was live at the same moment.**

Drive a route once and keep the recording. A receiver can then be tested against identical conditions as many times as you like, so a firmware A/B test compares two runs on the same recording, not two drives on different days.

This repository starts with the **recorder**. The **player**, which sends a recording back into a receiver over coax, will be added here later (see [Roadmap](#roadmap)).

> **Status: works on one rig.** Two B200-class radios on macOS (Apple Silicon) with MacPorts UHD. A 30-minute static capture, replayed later, gave a centimetre-level RTK FIXED solution that held 100% of the time from the first fix on. **Linux: untested.**
>
> **Hardware re-test pending.** The 1PPS check, the start sequence and the correction client were reworked after that capture. The reworked code passes its tests against simulated radios but has not yet run on real ones.

---

## What it records

| | L1 leg | L2 leg |
|---|---|---|
| Centre frequency | 1584.5 MHz | 1223 MHz |
| Sample rate | 56 Msps | 56 Msps |
| Signals inside the band | GPS L1 C/A, Galileo E1, BeiDou B1I, GLONASS G1 | GPS L2C, Galileo E5b, BeiDou B2I, GLONASS G2 |
| Format on disk | raw interleaved I/Q, `sc16` (4 B/sample) or `sc8` (2 B/sample) | same |

It does not record positions or decoded messages. It records the actual waveform, so any receiver that tracks those signals can be tested against a recording.

In the same process, the recorder can log an **NTRIP correction stream** (RTCM3 or SPARTN, detected automatically) against the same time anchor as the RF. A replay can then feed corrections at the offsets they originally arrived at.

## Why two radios and one clock

The AD936x inside a B200 has a single receive LO, so one radio cannot tune to both 1575 and 1227 MHz at once. That takes two radios. Two radios must also **start sampling at exactly the same instant**:

- A dual-frequency receiver uses the difference in arrival time between the bands.
- A start skew between legs looks to it like a range error of *c × skew*, about **30 cm per nanosecond** and 300 km per millisecond.
- The receiver still reports a position and healthy signal levels, but never reaches its best solution. Nothing at replay time can fix a recording with skew baked in.

So both radios:

1. lock to a shared **10 MHz** reference and **1PPS** from a GPS-disciplined oscillator through a distribution amplifier,
2. are opened by **one process**,
3. set their device clocks on the same PPS edge,
4. start streaming at one nominated future device time.

With both legs at the same sample rate, the first samples carry **identical device timestamps**. The recorder won't start if a radio has no 1PPS, or if the two clocks latched the PPS even one 17.86 ns tick apart. At different rates the skew changed from run to run (479 ns once, 1458 ns the next), so the recorder refuses mismatched rates.

## Hardware

![RF and clock chain](docs/img/recorder-rf-clock.svg)

One multi-band antenna feeds both radios through a bias tee and a splitter. A GPSDO and a distribution amplifier give both radios the same 10 MHz and 1PPS. A USB hub carries the two radios to the laptop, and the capture SSD has a laptop port of its own. The rig runs from mains or a vehicle's 12 V socket.

- [docs/hardware.md](docs/hardware.md): wiring of the RF, clock, USB and power chains, with diagrams.
- [docs/bom.md](docs/bom.md): every part, with links and prices. About **$2,800** including a 2 TB SSD, not counting the laptop.
- [hardware/3d-print](hardware/3d-print/README.md): STL files for the base plate, its feet and the bias-tee plate.

**Keep the SSD off the radio hub.** Two legs at 56 Msps sc16 need 448 MB/s, about half of what a USB 3.2 hub delivers in practice. A disk on the same hub competes with the radios. A radio that loses its turn drops samples, and the recorder zero-fills them so timing stays correct, but that data is gone.

## Software

- **UHD with its Python API.** Tested with MacPorts `uhd` 3.15 and MacPorts `python3.10`. Homebrew's UHD formula was missing a working Python API when tested, so use MacPorts on macOS. On Linux, your distribution's `python3-uhd` should work but is untested.
- **numpy.** The analysis scripts need it too, in whichever `python3` runs them.
- **pyserial**, only for a live `--gga serial:` source. Otherwise the correction client uses the standard library alone.

Check that the interpreter can see UHD:

```bash
/opt/local/bin/python3.10 -c "import uhd, numpy; print(uhd.usrp.MultiUSRP)"
```

## Quick start

**1. Find your radios and check the clock.**

```bash
uhd_find_devices | grep serial
export B1=AAAA B2=BBBB      # your L1 and L2 radio serials
/opt/local/bin/python3.10 scripts/b200_coherent.py probe --serials $B1,$B2 --mcr 56e6
```

`probe` confirms both radios see the external 10 MHz and 1PPS, and that their clocks align. About one session in ten comes up one tick apart. That is normal, and both `probe` and `record` re-open the radios and try again. Don't record until `probe` passes.

**2. Check the machine can sustain the data rate.**

```bash
export VOLUME=/Volumes/GNSS-DATA      # the capture SSD
python3 scripts/chain_check.py --volume $VOLUME --serials $B1,$B2
```

It tests the disk alone, the radios alone, then both together. Two radios that pass one at a time can still fail together when they share a USB controller.

**3. Record.**

```bash
export GGA=37.0,-122.0,30             # approximate antenna position: lat,lon,alt_m
export CASTER=caster.example.com:2101 MOUNT=MYMOUNT
# export NTRIP_USER=... NTRIP_PASS=...   in your shell, never in a file

/opt/local/bin/python3.10 scripts/b200_coherent.py record \
  --serials $B1,$B2 --mcr 56e6 \
  --freqs 1584.5e6,1223e6 --rates 56e6,56e6 --autogain \
  --fmt sc16 --duration 600 \
  --ntrip "$CASTER:$MOUNT:$NTRIP_USER:$NTRIP_PASS" \
  --gga $GGA \
  --out $VOLUME/my_capture
```

- `--autogain` ramps each leg's gain until the ADC level is healthy, backs off near clipping, then **freezes** the gain for the whole capture. A gain that moved mid-capture would bake a time-varying scale factor into the recording.
- `--ntrip` is optional. Without it you get RF only. The caster login is checked before the radios start. The password is visible in the process list while the recorder runs, so don't use this on a shared machine.
- `--out` must be a new directory. The recorder won't overwrite an existing capture.
- `--gga` tells a localized caster where you are. Use a fixed `LAT,LON[,ALT]` for a stationary capture and **`serial:/dev/<port>[:baud]` from a live NMEA receiver on a drive**. A fixed position on a moving capture parks a VRS base at the start point while the vehicle drives away. South of the equator, write `--gga static:-33.9,151.2` so the minus sign isn't read as an option.
- On macOS, turn off Spotlight indexing on the capture volume first: `sudo mdutil -i off $VOLUME`.

**4. Check the capture before you trust it.**

```bash
python3 scripts/iq_check.py --load $VOLUME/my_capture --acquire
```

## Output

```
my_capture/
├── L1_1584.5MHz_56Msps.sc16     raw I/Q, L1 leg
├── L2_1223.0MHz_56Msps.sc16     raw I/Q, L2 leg
├── run.json                     everything needed to replay it coherently
└── corrections.jsonl            the correction stream, if --ntrip was given
```

**Size:** 224 MB/s per leg at sc16. A 10-minute capture is about **270 GB**, and 30 minutes is about **806 GB**. `scripts/to_sc8.py` converts to sc8 to halve that; measured level change is +0.069 dB. It leaves the originals and `run.json` as they are.

**`run.json`** holds:
- `status`: `complete` means full length and aligned. Anything else (`incomplete`, `interrupted`, `misaligned`, `FAILED-writer`, or `streaming` if the recorder died) means don't trust it without looking, and the recorder exits non-zero;
- the arming time, the commanded start in device time (`t0_device_s`) and the UTC of the first RF sample (`utc_rf_start`);
- per leg: frequency, rate, frozen gain, sample count, overflow count, dropped-sample gaps (`gap_samples`), and the first sample's own device time (`first_ts`);
- the measured offset between the legs' first samples (`measured_offset_ns`);
- a summary of the correction stream: format, mountpoint, start time, chunk count, and whether GGA went stale.

**`corrections.jsonl`** starts with a header line (start UTC, mountpoint, detected format, GGA source). Each following line is `{"t": <seconds since start>, "d": "<base64 bytes>"}`, exactly as received from the caster.

**Dropped samples are zero-filled at the right position.** A sample stamped with device time *T* always lands at file offset *(T − first_ts) × rate*. A drop becomes a short silence, not a time shift, and `run.json` records it.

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
python3 scripts/iq_check.py --load sample_10s --acquire
```

GitHub limits the size of each file, so the 1-minute sample comes in parts. Download all four, then join and unpack them in one step:

```bash
cat sample_60s.tar.gz.part-* | tar xzf -
```

`SHA256SUMS.txt` in the release has the checksums of the downloads.

Expect the verdict `PASS WITH WARNINGS`. The warnings are about narrow spurs on the L2 leg: harmonics of the 10 MHz reference at 1200 and 1210 MHz, which raise the noise on Galileo E5b by an estimated 1–3 dB, and one weak unidentified spur near 1202 MHz.

The samples have no correction stream: correction providers' terms usually forbid redistributing their data.

## Checking a capture

`iq_check.py` answers four questions:

1. **Integrity.** Did every sample reach disk, is the capture as long as requested, did the recorder finish, and are the legs aligned?
2. **Levels.** Are ADC levels healthy across the whole file? The recorder only sets levels at the start, so a loose antenna 20 minutes in only shows up here.
3. **Spectrum.** Does each leg look like a GNSS band: filter shape present, no strong narrowband interferers?
4. **Satellites** (`--acquire`). Does the L1 leg contain real, acquirable GPS satellites? This FFT-based C/A acquisition search is the only check that proves the file is GNSS data and not well-formed noise.

`make_synthetic_gps.py` builds a capture with known satellites buried in noise, so the acquisition search can be checked against ground truth.

## Scripts

| Script | What it does |
|---|---|
| `b200_coherent.py` | The recorder: `probe` and `record` |
| `corrections.py` | NTRIP v1/v2 client with reconnect, RTCM3/SPARTN detection, GGA sources (fixed, live serial NMEA). Imported, not run |
| `iq_check.py` | Capture QC, including satellite acquisition |
| `make_synthetic_gps.py` | Synthetic L1 capture for testing `iq_check.py` |
| `to_sc8.py` | sc16 → sc8 conversion |
| `cut_capture.py` | Cuts a time window out of a capture, both legs aligned, for sharing |
| `chain_check.py` | Can this machine sustain the rate? Tests disk alone, radios alone, then both together |
| `port_check.py` | Which port is the antenna on, on each radio? |

Run the hardware-free tests with `scripts/run_tests.sh`. They use simulated radios and a fake caster, so they check the logic, not your hardware. `pip install pyflakes` adds the lint step.

## Lessons that cost bench time

- **Two separate `rx_samples_to_file` processes cannot start together.** The OS schedules them whenever it likes. One process, one PPS edge.
- **Use the same sample rate on both legs.** Mismatched rates give skew that changes from run to run.
- **Freeze the gain.** AGC during a capture becomes amplitude modulation on replay.
- **Use live GGA on a moving capture,** or a VRS caster serves corrections for where you started.
- **USB topology matters more than USB speed.** Two radios that pass one at a time can still drop samples together when they share a controller.
- **Measure the disk's closing write rate, not the average.** An SLC cache flatters the first minutes of a 750 GB capture.

## Legal

Receiving and recording GNSS signals is legal in most places. Correction streams are another matter: many providers' terms forbid redistributing their data, so read yours before publishing a `corrections.jsonl`.

A recording also reveals where it was made: anyone can compute the antenna's position from the samples.

**Never transmit a recording over the air.** Re-radiating GNSS signals, even at low power, can disrupt every receiver nearby, aircraft included, and is illegal almost everywhere. The player will replay into a receiver **over coax only**.

## Roadmap

- [x] Recorder: coherent dual-band capture, correction logging, capture QC
- [ ] Player: coherent playback, programmable attenuator, time-aligned correction replay, receiver scoring
- [ ] L5/E5a band (needs a third radio)
- [ ] Linux test reports

## License

Copyright 2026 Denis Krupennikov. Licensed under the [Apache License, Version 2.0](LICENSE).
