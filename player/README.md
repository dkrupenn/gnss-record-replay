# Player

Sends a recording back into a GNSS receiver over coax: L1 and L2 from two USRP B200-class radios on one clock, with each correction message sent at the offset it originally arrived at. Then it scores how well the receiver did. Part of [gps-recorder-player](../README.md).

> **Over coax only.** Never connect an antenna to a transmitting radio. Re-radiating GNSS signals can disrupt every receiver nearby, aircraft included, and is illegal almost everywhere.

> **Status: works on one rig** (macOS, MacPorts UHD, u-blox ZED-F9R). A static capture reached RTK FIXED in 61–75 s in five runs out of five, and held it for the 60 s each run was scored. An earlier version of the scripts held it through a full 30-minute replay. A 200 s clip looped for 27 minutes without an underflow. **Linux: untested.**

**Run the commands on this page from the `player/scripts/` folder.** Keep `recorder/` next to `player/`: the player uses the recorder's code to open and align the radios.

## How it works

```
capture ── radio 1 (L1) ── pad ─┐
   │                            ├─ combiner ── attenuator ── receiver
   │   ┌── radio 2 (L2) ── pad ─┘                               │
   └───┴── corrections.jsonl ────────── USB or UART ────────────┘
```

- **Both legs start at one instant** of the shared 10 MHz and 1PPS, as in the recorder. A start skew between them is a range error of about 30 cm per nanosecond, and no receiver can fix on that.
- **Corrections follow the RF.** The RF program writes the time of its first sample to a small file, and the correction program sends every message relative to it.
- **The receiver is cold-started first,** so nothing carries over from the last run.
- **A run that went wrong says so.** Transmit underflows, a lost clock lock, a receiver that stopped answering or a level that was not set are reported as rig faults, not as receiver results.

## Hardware

![RF and clock chain](docs/img/player-rf-clock.svg)

Each radio transmits one band through a 30 dB pad. A combiner joins the bands, a programmable attenuator sets the level, and a splitter feeds two receivers: a reference receiver in a shielded box, and the one you are testing. A GPSDO and a distribution amplifier keep both radios on one clock.

- [docs/hardware.md](docs/hardware.md): wiring of the RF, clock, USB and power chains and the reference receiver, with diagrams.
- [hardware/3d-print](hardware/3d-print/README.md): STL files for the two boards, the radio braces and the feet.
- [docs/bom.md](docs/bom.md): every part, with links and prices. About **$3,500** including a 2 TB SSD and the reference receiver, not counting the laptop. The recorder's radios, clock, SSD and hub do both jobs.

### Photos

Click a photo for the full-size version.

| | |
|---|---|
| [![Main board, with the reference receiver's box on top](photos/small/IMG_2708.jpg)](photos/IMG_2708.jpeg)<br>Main board, with the reference receiver's box on top | [![Main board from the radio side](photos/small/IMG_2709.jpg)](photos/IMG_2709.jpeg)<br>Main board from the radio side |
| [![RF side: pads, combiner, attenuator and splitter](photos/small/IMG_2711.jpg)](photos/IMG_2711.jpeg)<br>RF side: pads, combiner, attenuator and splitter | [![10 MHz and 1PPS cables, close up](photos/small/IMG_2710.jpg)](photos/IMG_2710.jpeg)<br>10 MHz and 1PPS cables, close up |
| [![Inside the reference receiver's box](photos/small/IMG_2706.jpg)](photos/IMG_2706.jpeg)<br>Inside the reference receiver's box | [![Power board](photos/small/IMG_2712.jpg)](photos/IMG_2712.jpeg)<br>Power board |

**Building less than this?** The programmable attenuator (a Mini-Circuits RUDAT or RCDAT) is optional, but without it you set the level by swapping pads. With one receiver you need neither the second splitter nor the box. Always keep a DC block in front of a receiver that puts antenna power on its RF input. Most do.

## Software

- **UHD with its Python API,** as for the [recorder](../recorder/README.md#software).
- In your normal `python3`:

```bash
pip install numpy pyubx2 pyserial hid
brew install hidapi        # the library behind "hid"; Debian/Ubuntu: libhidapi-hidraw0
```

`run_cmfix.sh` uses two Pythons: `python3` for the receiver and the attenuator, and `UHD_PYTHON` for the radios (MacPorts `python3.10` if it is installed).

## Quick start

**1. Name your hardware.**

```bash
uhd_find_devices | grep serial
export CMFIX_SERIALS=AAAA,BBBB               # the L1 radio, then the L2 radio
export CMFIX_PORT=/dev/cu.usbmodemNNNN       # the receiver
export CAPTURE=/Volumes/GNSS-DATA/my_capture
python3 rudat.py info
```

**2. Find the level, from the weakest signal up.** Too much signal is the failure to avoid: it overloads the receiver, and a u-blox receiver driven much too hard can stop answering until its USB is unplugged. So start at maximum attenuation, which `rudat.py info` prints for your model (90 dB here). In one terminal:

```bash
python3 rudat.py set 90
/opt/local/bin/python3.10 b200_replay.py --serials $CMFIX_SERIALS \
  --load $CAPTURE --gains 89.75,89.75 --repeat 0
```

In a second one, which needs `CMFIX_PORT` set too:

```bash
python3 atten_sweep.py --port $CMFIX_PORT --settings 60,55,50,45,40,35,30
```

It steps down, stops once the receiver has turned its own gain down by a fifth, puts the attenuator back, and suggests a setting. If it never sees a signal, continue with lower settings. Stop the first terminal with Ctrl-C when done.

**The setting is only right for that TX gain and those pads and cables.** On the reference rig, with 89.75 dB TX gain and a 30 dB pad on each TX port, it is 25 dB. Don't copy that number to a different chain.

**3. Measure.** Use the setting from step 2 instead of 40:

```bash
./run_cmfix.sh 40 first $CAPTURE --hold 180 --duration 600
```

This sets the attenuator, cold-starts the receiver, plays the RF and the corrections, stops 180 s after the first RTK fix, and prints a summary. Ctrl-C stops everything and still prints it.

**No corrections in the capture?** That includes the [published samples](../README.md#sample-captures). Measure on the RF alone:

```bash
./run_cmfix.sh 40 sample ~/Downloads/sample_300s --rf-only
```

A cold receiver has to decode the orbits from the signal first. A ZED-F9R took about 30 s, so the 1-minute sample leaves only half a minute of navigation; use the 5-minute one.

## Reading the result

| Line | Meaning |
|---|---|
| `FIXED after` | How much of the time the fix held once it was reached. **Compare runs by this** |
| `time to FIXED` | Varied from 60 to 355 s at one identical setting, so one run says little |
| `held FIXED` | The whole run, including the time to reach the fix |
| `carrier` | Satellites with carrier lock per band. A fix needs both bands |
| `RF health` | Whether the radios kept up. An underflow puts the two legs out of step, and what follows it measures the rig, not the receiver |
| `valid` | `yes`, or why this run says nothing about the receiver. `repeat_cmfix.sh` and `sweep_level.sh` leave out the runs that are not valid |

**Don't rank settings by C/N0.** On the reference rig a setting with 2.5 dB more C/N0 held the fix 1.5% of the time against 25–36%.

**Repeat before you conclude.** The same capture at the same level has given 100%, 100% and then 57.9%:

```bash
./repeat_cmfix.sh -n 5 40 baseline $CAPTURE
```

The batch ends with `compare_runs.py`, which checks something the receiver cannot tell you: whether the fixes were **right**. Every run replays the same signal, so every correct fix must give the same position. A static capture needs two separate fixes, from one run or several. A drive needs two runs or more.

To compare attenuator settings properly:

```bash
./sweep_level.sh --settings 31,28,25 --capture $CAPTURE
```

## Receivers

| `--receiver` | Works with | What it can do |
|---|---|---|
| `ublox` (default) | u-blox receivers over UBX; used with a ZED-F9R | Cold start, set-up, carrier lock per band, corrections used |
| `nmea` | Any receiver that sends NMEA 4.10/4.11 GGA, GSA and GSV | Scores the fix. Cold start and set-up are up to you: without a cold start, one test run lost its fix. Tested with a ZED-F9R's NMEA output, not with another maker's receiver |

**What it changes on a u-blox receiver.** Most of it is in RAM only and is gone after a power cycle: the correction input, the output messages, NMEA off, RTK fixed mode, and the automotive dynamic model. One setting lasts longer: **sensor fusion is switched off in battery-backed memory too,** because the IMU sits still while the signal says it is moving. On a board with a backup battery it stays off after a power cycle. Turn `CFG-SFCORE-USE_SF` back on before the receiver goes into a vehicle.

SPARTN corrections on a ZED-F9R need firmware HPS 1.30 or later.

**A device with its own NTRIP client** can be tested through it: add `--serve <this computer's address>:2101` and point the device's caster setting there. There is no password, so use it on a bench network only.

## Scripts

| Script | What it does |
|---|---|
| `run_cmfix.sh` | One complete measurement |
| `repeat_cmfix.sh` | The same measurement N times, then compared |
| `sweep_level.sh` | Ranks attenuator settings by how well the fix holds |
| `atten_sweep.py` | Finds a starting setting for a new chain in a few minutes (u-blox only) |
| `compare_runs.py` | Did the runs fix on the same position? |
| `b200_replay.py` | Transmits the two legs |
| `replay_corrections.py` | Sends the corrections and scores the receiver |
| `rudat.py` | Reads and sets the programmable attenuator |
| `receivers.py`, `ublox_receiver.py`, `nmea_receiver.py` | The receiver interface and its two adapters. Imported, not run |
| `stop_signals.py` | Clean stop on Ctrl-C, `kill` or a closed terminal. Imported, not run |

Every script explains itself with `--help`. `run_tests.sh` runs all the checks without hardware, in about a minute.

## Lessons that cost bench time

- **Send sc8 over USB, even from an sc16 file.** At 56 Msps on both legs, sc16 underflowed in 5 of 10 runs, and every one of those lost the fix. sc8 gave 5 clean runs of 5. It is the default.
- **Cold-start the receiver before the RF starts, not after.** The reset takes about 35 s, and corrections sent late are no use to it.
- **Put pads right at the TX ports.** An unshielded receiver board or a leaky cable re-radiates the replay, and other receivers in the room pick it up. The weaker the signal in the cabling, the less gets out.
- **One program per serial port.** Two readers each get part of every message, and the receiver never seems to fix.
- **Looping is not a return journey.** At the end of the capture, time and position jump back to the start, and the receiver has to re-acquire. With a 200 s clip it was back at RTK FIXED about 30 s into each lap. Record a round trip if you need one.
