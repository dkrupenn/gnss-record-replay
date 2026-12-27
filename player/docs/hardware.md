# Player hardware

How the player is wired. Part IDs (R1, C3, U4, …) refer to the player's [bill of materials](bom.md).

> **Over coax only.** The one antenna in this build, R5, feeds the GPSDO. Never connect an antenna to a radio's TX port or to either splitter output. Re-radiating GNSS signals can disrupt every receiver nearby, aircraft included, and is illegal almost everywhere.

The player has three chains and a boxed receiver:

- **RF and clock:** the replayed signal from both radios to two receivers, and one shared reference that keeps the radios in step.
- **USB:** the recording from the SSD to the laptop and on to the radios, plus control of the attenuator and the receiver.
- **Power:** 12 V and 20 V from mains.
- **Reference receiver:** a receiver in a shielded box that sees every replay.

## RF and clock chain

![RF and clock chain](img/player-rf-clock.svg)

### RF path: radios to receivers

1. Screw a 30 dB pad R6 directly onto the **TX/RX A** port of each radio R1.
2. Connect the two pads to ports **1** and **2** of the combiner (the first R4) with two cables C1.
3. Connect the combiner's **S** port to the attenuator R8 with a cable C1, and the attenuator to the **S** port of the splitter (the second R4) with another.
4. Connect splitter output **1** to the SMA connector on the [reference receiver](#reference-receiver) with the last cable C1.
5. Screw the DC block R7 onto splitter output **2**, and run the 6 ft cable C4 from it to the receiver under test (DUT).

R4 is one part used twice. It works in both directions: as a combiner it adds the L1 and L2 legs into one coax, as a splitter it gives two receivers the same signal.

**Why the pads sit on the radios.** Everything after a pad carries a signal 30 dB weaker, so cables and connectors leak that much less into the room. The attenuator R8 then sets the final level. The two add up, and only the total matters to the receiver: change a pad and the attenuator setting must be found again (see [Find the level](../README.md#quick-start)).

**Why there are two DC blocks.** Most receivers put antenna power on their RF input. R7 keeps the DUT's off the splitter, and E6 does the same for the reference receiver.

**Terminate what you leave open.** Put a 50 Ω terminator R9 on each radio's unused **RX2 A** port. When no DUT is connected, put one on the DC block too, in place of C4: an open cable end radiates the replay and upsets the level at the other output. The terminators are optional for a fix, but they keep the replay out of other receivers in the room. They are for RF ports; leave unused 1PPS outputs open, because those are logic signals.

### Clock path: one reference for both radios

1. Connect the GPS antenna R5 to the GPSDO R2's **GPS** input.
2. Connect the GPSDO's **10 MHz** output to the distribution amplifier R3's **EXT 10M IN** with cable C2 (SMA to BNC).
3. Connect R3's two **10 MHz** outputs to each radio's **10 MHz** reference input, and its two **1PPS** outputs to each radio's **PPS IN**. Use the four cables C3, all the same length.

Both radios must start transmitting at the same instant. Any offset between the L1 and L2 legs looks to a receiver like a range error of about 30 cm per nanosecond, and it will not fix.

The GPS antenna R5 only steers the GPSDO. Without it, the GPSDO free-runs. The two radios still share one reference, so the replay stays coherent, but that reference drifts slightly off 10 MHz. The receiver sees that as a small extra clock error of its own, the same on every satellite.

## USB chain

![USB chain](img/player-usb.svg)

1. Connect laptop port 1 to the NVMe enclosure U1 (holding the 2 TB SSD U2) with a 1 ft USB4 cable U5.
2. Connect laptop port 2 to the hub U4 with the 6 ft USB4 cable U6.
3. Connect two of the hub's USB-C ports to the USB 3.0 port on each radio R1 with the cables U3.
4. Connect the hub's third USB-C port to the reference receiver with the second cable U5.
5. Connect the hub's USB-A port to the attenuator R8 with cable U7.

That fills the hub. It also powers everything on it: both radios, the attenuator and the reference receiver.

**Keep the SSD on its own laptop port.** The replay reads the drive and feeds the radios at the same time. An sc16 recording is read at 448 MB/s, and a radio that waits for data underflows, which puts the two legs out of step. The radios themselves are fed sc8 by default, 112 MB/s each: at sc16 they underflowed in half the test runs on this same hub.

## Power chain

![Power chain](img/player-power.svg)

Power is made on one board and used on another, so the mains wiring stays away from the radios.

**Power board**

1. The power cord P7 plugs into the panel inlet P6, which feeds the power supply P2 (110 V AC to 12 V DC).
2. P2's 12 V output goes to the first splice block P4.
3. One output pair of P4 feeds the step-up converter P1 (12 V to 20 V). Another goes to the main board.
4. P1's 20 V output goes to the first splice block P3, and from there to the main board.

**Main board**

Two splice blocks receive the power: the second P4 takes the 12 V, the second P3 the 20 V.

| Load | Gets | How |
|---|---|---|
| GPSDO R2 | 12 V | second splice P4 → DC pigtail P8 |
| Distribution amp R3 | 12 V | second splice P4 → DC pigtail P8 |
| USB hub U4 | 20 V | second splice P3 → DC pigtail P5 |

> **Never join P3 to P4.** P4 carries 12 V and P3 carries 20 V. Joined, they put 20 V on the GPSDO and the distribution amplifier. Label the blocks. The plugs help: the 20 V pigtail P5 is 5.5 × 2.5 mm, the 12 V pigtails P8 are 5.5 × 2.1 mm. Check the voltage and polarity at every plug with a meter before you connect a load.

> **Mains voltage.** Unplug the cord before you open the power board, cover the terminals of P2 and P6, and connect the earth wire to the power supply.

The radios' own DC jacks are unused: the hub powers them over USB.

## Reference receiver

![Reference receiver](img/player-receiver.svg)

A bare receiver board picks up signals from the room and leaks the replay back into it. Boxed, it does much less of both.

1. **RF:** mount the bulkhead connector of the cable E3 in the wall of the enclosure E1. Inside, connect E3 to the DC block E6, E6 to the right-angle cable E8, and E8 to the SMA connector of the receiver E2.
2. **USB:** mount the panel connector of the cable E4 in the wall. Inside, connect it to the receiver's USB-C port through the 180° adapter E5.
3. **Lid:** screw it down, then cover the seam with the copper tape E7.

The shield is only as good as its joints. The SMA bulkhead, the shell of the USB connector and the tape must all touch bare metal. USB cables carry noise and signal through the wall on their shield, so the shell matters most.
