# Recorder hardware

How the recorder is wired. Part IDs (R1, C3, U4, …) refer to the [bill of materials](bom.md).

The recorder has three chains:

- **RF and clock:** the GNSS signal from the antenna to both radios, and one shared reference that keeps the radios in step.
- **USB:** the data from the radios to the laptop, and from the laptop to the SSD.
- **Power:** 12 V from mains or a vehicle, converted for every part that needs it.

## RF and clock chain

![RF and clock chain](img/recorder-rf-clock.svg)

### RF path: antenna to radios

1. Connect the GNSS antenna R4 to the adapter C6, then C6 to the bias tee R5's **RF&DC** port with the 24-inch cable C3.
2. Connect the bias tee's **RF** port to the splitter R6's input **S** with cable C2.
3. Connect splitter outputs **1** and **2** to the **RX2 A** port of each radio R1 with the 90° cables C1.

The antenna is active: its built-in amplifier takes 5 V, which the bias tee feeds up the coax from its **DC** port (see [Power chain](#power-chain)).

The bias tee goes before the splitter on purpose. Its RF port blocks DC, so the 5 V reaches only the antenna, never the splitter or the radios.

### Clock path: one reference for both radios

1. Connect the GPS antenna R7 to the GPSDO R2's **GPS** input.
2. Connect the GPSDO's **10 MHz** output to the distribution amplifier R3's **EXT 10M IN** with cable C4 (SMA to BNC).
3. Connect R3's two **10 MHz** outputs to each radio's **10 MHz** reference input, and its two **1PPS** outputs to each radio's **PPS IN**. Use the four cables C5, all the same length.

Both radios must sample at the same instant. Any start offset between the L1 and L2 recordings looks to a receiver like a range error of about 30 cm per nanosecond. The distribution amplifier makes its 1PPS by dividing the same 10 MHz it distributes, so both radios get identical 10 MHz and identical PPS edges, and the two can never disagree.

The GPS antenna R7 only steers the GPSDO. Without it, the GPSDO free-runs. The radios still share one reference, so the recording stays coherent, but that reference drifts slightly off 10 MHz. Fit R7 whenever the GPSDO can see the sky.

The 1PPS is not aligned to UTC: it is divided down from the 10 MHz. The recording's UTC timestamps come from the laptop clock, and so do the correction-stream timestamps, so keep the laptop synced to network time.

## USB chain

![USB chain](img/recorder-usb.svg)

1. Connect laptop port 1 to the NVMe enclosure U1 (holding the 2 TB SSD U2) with the 1 ft USB4 cable U5.
2. Connect laptop port 2 to the hub U4 with the 6 ft USB4 cable U6.
3. Connect two hub ports to the USB 3.0 port on each radio R1 with the cables U3.

The hub also powers both radios over USB.

**Why the SSD gets its own port.** At 56 Msps with 4 bytes per sample, each radio streams 224 MB/s, so the pair needs 448 MB/s. A USB 3.2 Gen 2 hub carries roughly 1 GB/s in practice, so the radios alone take about half of it. A disk on the same hub would compete with them, and a radio that loses its turn drops samples. Give the SSD its own laptop port, and run `scripts/chain_check.py` to confirm the machine can sustain the rate.

## Power chain

![Power chain](img/recorder-power.svg)

The recorder runs from either of two 12 V inputs:

- **Mains:** the power cord P9 plugs into the panel inlet P11, which feeds the power supply P2 (110 V AC to 12 V DC).
- **Vehicle:** the cigarette-lighter plug cable P10 connects through the 2-pin connector P8.

Both inputs land on the lever splice block P4, which is the 12 V bus.

> **Connect only one input at a time.** P4 joins both 12 V inputs directly, so connecting both ties the power supply to the vehicle's electrical system. If you build one, a changeover switch or an ideal-diode OR module ahead of P4 removes the risk. Fuse the vehicle input if your plug cable has no fuse of its own.

From the 12 V bus:

| Load | Gets | How |
|---|---|---|
| GPSDO R2 | 12 V | DC pigtail P12 |
| Distribution amp R3 | 12 V | DC pigtail P12 |
| GNSS antenna R4 | 5 V | buck converter P3 → bias tee R5's DC port → up the coax |
| USB hub U4 | 20 V | step-up converter P1 → splice P5 → DC pigtail P6 |
| USB outlet P7 | 12 V | direct; spare USB power |

The radios' own DC jacks are unused: the hub powers them over USB.

A running vehicle holds its 12 V system at 13.8–14.4 V. Check that everything fed directly from the bus accepts that.
