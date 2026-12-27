# Player bill of materials

IDs match the labels in [hardware.md](hardware.md) and the diagrams. They are the player's own: R4 here is not the recorder's R4. Prices are what was paid in 2026, in USD. Links are examples, not endorsements; any part with the same specification will do.

**Already built the recorder?** The radios, clock, SSD, hub and one splitter are the same parts, so one set can do both jobs, one at a time. The player adds a second splitter, the pads, the attenuator, a DC block and a receiver.

## Radio, RF and clock

| ID | Qty | Unit | Part | Notes |
|---|---|---|---|---|
| R1 | 2 | $475 | [USRP B200-compatible SDR (AD9361)](https://www.aliexpress.us/item/3256810439067921.html) | Clone of the Ettus B200. One per band |
| R2 | 1 | $199 | [10 MHz sine-wave GPSDO](https://www.amazon.com/dp/B092M8L37N) | 10 MHz reference |
| R3 | 1 | $170 | [FDIS-2 4-channel 10 MHz / 1PPS distribution amplifier (OCXO)](https://www.ebay.com/itm/389192487266) | Sends the same 10 MHz and 1PPS to both radios. Listings change; search "BG7TBL FDIS-2" |
| R4 | 2 | $105 | [2-way splitter/combiner, Mini-Circuits ZAPD-2-252-S+](https://www.minicircuits.com/WebStore/dashboard.html?model=ZAPD-2-252-S%2B) | One combines the two radios, one splits the result to two receivers |
| R5 | 1 | $9 | [GPS antenna, SMA](https://www.amazon.com/dp/B07R7RC96G) | Disciplines the GPSDO only |
| R6 | 2 | $22 | [30 dB fixed attenuator, Mini-Circuits VAT-30A+](https://www.minicircuits.com/WebStore/dashboard.html?model=VAT-30A%2B) | One on each radio's TX port |
| R7 | 1 | $30 | [DC block, Mini-Circuits BLK-18-S+](https://www.minicircuits.com/WebStore/dashboard.html?model=BLK-18-S%2B) | Protects the splitter from the antenna power of the receiver under test |
| R8 | 1 | $300 | [Programmable attenuator, Mini-Circuits RUDAT-6000-90](https://www.minicircuits.com/WebStore/dashboard.html?model=RUDAT-6000-90) | 0–90 dB in 0.25 dB steps, set over USB |
| R9 | 10 | $6.50 | [SMA male 50 Ω terminator](https://www.amazon.com/dp/B0BBVT3DLY) | Optional, not in the total. For unused RF ports. Sold in pairs at $13 |

## RF cables

| ID | Qty | Unit | Part | Used for |
|---|---|---|---|---|
| C1 | 5 | $28 | [SMA-M 90° to SMA-M 90°, 6 in, Mini-Circuits 086-6SMR+](https://www.digikey.com/en/products/detail/mini-circuits/086-6SMR/16682931) | Pads → combiner (2), combiner → attenuator, attenuator → splitter, splitter → reference receiver |
| C2 | 1 | $19 | [SMA-M to BNC-M, 6 in](https://www.amazon.com/dp/B086JJBMW1) | GPSDO → distribution amp |
| C3 | 4 | $14 | [SMA-M to SMA-M, 6 in, RG316](https://www.amazon.com/dp/B0FZ89GGM8) | Distribution amp → radios (10 MHz and 1PPS) |
| C4 | 1 | $68 | [SMA-M to SMA-M, 6 ft, Mini-Circuits 141-72SM+](https://www.digikey.com/en/products/detail/mini-circuits/141-72SM/20526662) | DC block → receiver under test |

## USB chain

| ID | Qty | Unit | Part | Used for |
|---|---|---|---|---|
| U1 | 1 | $156 | [Portable NVMe enclosure, UGREEN 80 Gbps Thunderbolt 5](https://www.amazon.com/dp/B0DP9GYKVX) | Capture drive |
| U2 | 1 | $372 | [SSD, Samsung 9100 PRO 2 TB, PCIe 5.0 x4 NVMe M.2 2280](https://www.amazon.com/dp/B0DX2DPJZ5) | Capture drive |
| U3 | 2 | $13 | [USB 3.2 Type-C to USB-B cable, 1.5 ft](https://www.amazon.com/dp/B0GXPGD2H2) | Hub → radios |
| U4 | 1 | $100 | [Thunderbolt 4 hub, Satechi Slim Hub](https://www.amazon.com/dp/B0BM1Q38T7) | Radios, attenuator and reference receiver. Has three USB-C ports and one USB-A |
| U5 | 2 | $15 | [USB4 / Thunderbolt 4 cable, 1 ft](https://www.amazon.com/dp/B0D1VJLH86) | Laptop → SSD, hub → reference receiver |
| U6 | 1 | $31 | [USB4 / Thunderbolt 4 cable, 6 ft](https://www.amazon.com/dp/B0D1VGG939) | Laptop → hub |
| U7 | 1 | $6 | [USB-A to Mini-B cable, 1 ft](https://www.amazon.com/dp/B0DQCKQKY7) | Hub → attenuator |

## Power

| ID | Qty | Unit | Part | Used for |
|---|---|---|---|---|
| P1 | 1 | $25 | [12 V → 20 V step-up converter, 3 A](https://www.amazon.com/dp/B0DP6PW3JN) | Hub power |
| P2 | 1 | $30 | [110 V AC → 12 V DC power supply, 300 W](https://www.aliexpress.us/item/3256807208787904.html) | Mains input |
| P3 | 1 | $20 | [Lever splicing connector, 2 in / 2 out](https://www.amazon.com/dp/B0CBP7WWML) | 20 V only: one on the power board, one on the main board. Check that the pack has two |
| P4 | 2 | $13 | [Lever splicing connector, 2 in / 4 out](https://www.amazon.com/dp/B09Q1WSKZM) | 12 V only: one on the power board, one on the main board |
| P5 | 1 | $9.48 | [5.5 × 2.5 mm male DC pigtails](https://www.amazon.com/dp/B0GH19471G) | Hub DC plug, 20 V |
| P6 | 1 | $6.99 | [IEC 320 C14 panel-mount inlet](https://www.amazon.com/dp/B081C32LWG) | Mains input |
| P7 | 1 | $9 | [Power cord](https://www.amazon.com/dp/B072LPBVP7) | Mains input |
| P8 | 2 | $11 | [5.5 × 2.1 mm male DC pigtails](https://www.amazon.com/dp/B08SJM2G52) | GPSDO and distribution amp DC plugs, 12 V |

## Reference receiver

A receiver in a shielded box that stays on the rig, so every replay is also seen by a receiver you know.

| ID | Qty | Unit | Part | Used for |
|---|---|---|---|---|
| E1 | 1 | $12 | [Aluminium enclosure, Hammond 1590BB](https://www.amazon.com/dp/B0002BBRAO) | The shield |
| E2 | 1 | $300 | [GNSS receiver, SparkFun ZED-F9R, GPS-22660](https://www.sparkfun.com/sparkfun-gps-rtk-dead-reckoning-breakout-zed-f9r-sma-qwiic.html) | The receiver |
| E3 | 1 | $7 | [SMA female bulkhead to SMA male cable](https://www.amazon.com/dp/B081BHHPHQ) | RF through the wall |
| E4 | 1 | $10 | [USB panel-mount adapter cable](https://www.amazon.com/dp/B0GRVZ62VR) | USB through the wall |
| E5 | 1 | $8 | [180° USB-C adapter](https://www.amazon.com/dp/B0BWDR7JMV) | Turns the plug around inside the box |
| E6 | 1 | $30 | [DC block, Mini-Circuits BLK-18-S+](https://www.minicircuits.com/WebStore/dashboard.html?model=BLK-18-S%2B) | Protects the splitter from the receiver's antenna power |
| E7 | 1 | $30 | [EMI copper foil shielding tape](https://www.amazon.com/dp/B007ZTAI7Y) | Seals the lid seam |
| E8 | 1 | $8 | [SMA male to female right-angle cable](https://www.amazon.com/dp/B091TCWBTY) | DC block → receiver |

## Mounting

| ID | Qty | Unit | Part |
|---|---|---|---|
| S1 | 1 | $9 | [M2.5 × 25 mm screws](https://www.amazon.com/dp/B0D7S1C4HB) |
| S2 | 1 | $8 | [M3 × 50 mm screws](https://www.amazon.com/dp/B0CG2B54ZG) |
| S3 | 1 | $8 | [M3 × 70 mm screws](https://www.amazon.com/dp/B0CG2C1HXJ) |
| S4 | 1 | $9 | [M3 × 90 mm screws](https://www.amazon.com/dp/B0D5LTQ28H) |
| S5 | 1 | $13 | [M2.3 × 8 mm self-tapping screws](https://www.amazon.com/dp/B0BM47WKNL), for the feet |

The two boards, the radio braces and the feet are 3D printed; see [the STL files](../hardware/3d-print/README.md). Filament is not in the totals.

## Totals

| Group | Cost |
|---|---|
| Radio, RF and clock | $1,912 |
| RF cables | $283 |
| USB chain (incl. SSD $372 and enclosure $156) | $721 |
| Power | $148 |
| Reference receiver | $405 |
| Mounting | $47 |
| **Total, excluding the laptop** | **$3,516** |

Not included: a laptop with two Thunderbolt 4 / USB4 ports (tested on an Apple Silicon MacBook Pro), and the receiver you want to test.
