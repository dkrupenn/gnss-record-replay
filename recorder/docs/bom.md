# Recorder bill of materials

IDs match the labels in [hardware.md](hardware.md) and the diagrams. Prices are what was paid in 2026, in USD. Links are examples, not endorsements; any part with the same specification will do.

## Radio, RF and clock

| ID | Qty | Unit | Part | Notes |
|---|---|---|---|---|
| R1 | 2 | $475 | [USRP B200-compatible SDR (AD9361)](https://www.aliexpress.us/item/3256810439067921.html) | Clone of the Ettus B200. One per band |
| R2 | 1 | $199 | [10 MHz sine-wave GPSDO](https://www.amazon.com/dp/B092M8L37N) | 10 MHz reference |
| R3 | 1 | $170 | [FDIS-2 4-channel 10 MHz / 1PPS distribution amplifier (OCXO)](https://www.ebay.com/itm/389192487266) | Sends the same 10 MHz and 1PPS to both radios. Listings change; search "BG7TBL FDIS-2" |
| R4 | 1 | $160 | [Multi-band GNSS antenna, L1/L2 (ArduSimple AS-ANT2B-CAL-L1L2-15SMA-00)](https://www.ardusimple.com/product/calibrated-survey-gnss-multiband-antenna-ip67/) | The sky being recorded. Active, 5 V |
| R5 | 1 | $82 | [Bias tee, Mini-Circuits ZFBT-4R2G-FT+](https://www.minicircuits.com/WebStore/dashboard.html?model=ZFBT-4R2G-FT%2B) | Feeds 5 V up the coax to R4 |
| R6 | 1 | $105 | [2-way splitter, Mini-Circuits ZAPD-2-252-S+](https://www.minicircuits.com/WebStore/dashboard.html?model=ZAPD-2-252-S%2B) | One antenna, two radios |
| R7 | 1 | $9 | [GPS antenna, SMA](https://www.amazon.com/dp/B07R7RC96G) | Disciplines the GPSDO only |

## RF cables and connectors

| ID | Qty | Unit | Part | Used for |
|---|---|---|---|---|
| C1 | 2 | $28 | [SMA-M 90° to SMA-M 90°, 6 in, Mini-Circuits 086-6SMR+](https://www.digikey.com/en/products/detail/mini-circuits/086-6SMR/16682931) | Splitter → radios |
| C2 | 1 | $21 | [SMA-M to SMA-M, 6 in, Mini-Circuits 086-6SM+](https://www.digikey.com/en/products/detail/mini-circuits/086-6SM/16682770) | Bias tee → splitter |
| C3 | 1 | $37 | [SMA-M to SMA-F, 24 in, Mini-Circuits 141-24SBSM+](https://www.digikey.com/en/products/detail/mini-circuits/141-24SBSM/20526844) | Antenna adapter → bias tee |
| C4 | 1 | $19 | [SMA-M to BNC-M, 6 in](https://www.amazon.com/dp/B086JJBMW1) | GPSDO → distribution amp |
| C5 | 4 | $14 | [SMA-M to SMA-M, 6 in, RG316](https://www.amazon.com/dp/B0FZ89GGM8) | Distribution amp → radios (10 MHz and 1PPS) |
| C6 | 1 | $8 | [SMA-F to SMA-F adapter, Mini-Circuits SF-SF50+](https://www.minicircuits.com/WebStore/dashboard.html?model=SF-SF50%2B) | Antenna cable to C3 |

## USB chain

| ID | Qty | Unit | Part | Used for |
|---|---|---|---|---|
| U1 | 1 | $156 | [Portable NVMe enclosure, UGREEN 80 Gbps Thunderbolt 5](https://www.amazon.com/dp/B0DP9GYKVX) | Capture drive |
| U2 | 1 | $372 | [SSD, Samsung 9100 PRO 2 TB, PCIe 5.0 x4 NVMe M.2 2280](https://www.amazon.com/dp/B0DX2DPJZ5) | Capture drive. ~800 GB per 30-minute capture |
| U3 | 2 | $13 | [USB 3.2 Type-C to USB-B cable, 1.5 ft](https://www.amazon.com/dp/B0GXPGD2H2) | Hub → radios |
| U4 | 1 | $100 | [Thunderbolt 4 hub, Satechi Slim Hub, USB 3.2 Gen 2](https://www.amazon.com/dp/B0BM1Q38T7) | Radios |
| U5 | 1 | $15 | [USB4 / Thunderbolt 4 cable, 1 ft](https://www.amazon.com/dp/B0D1VJLH86) | Laptop → SSD |
| U6 | 1 | $31 | [USB4 / Thunderbolt 4 cable, 6 ft](https://www.amazon.com/dp/B0D1VGG939) | Laptop → hub |

## Power

| ID | Qty | Unit | Part | Used for |
|---|---|---|---|---|
| P1 | 1 | $25 | [12 V → 20 V step-up converter, 3 A](https://www.amazon.com/dp/B0DP6PW3JN) | Hub power |
| P2 | 1 | $30 | [110 V AC → 12 V DC power supply, 300 W](https://www.aliexpress.us/item/3256807208787904.html) | Mains input |
| P3 | 1 | $15 | [Buck converter, 8–35 V in, 3–24 V out, 5 A](https://www.amazon.com/dp/B07KWX33X5) | 5 V antenna power |
| P4 | 1 | $16.04 | [Lever splicing connector, 2 in / 12 out](https://www.amazon.com/dp/B0CYDHKJPY) | 12 V bus |
| P5 | 2 | $5.69 | [Lever splicing connector, 1 in / 1 out](https://www.amazon.com/dp/B0C3M4H864) | 20 V to the hub pigtail |
| P6 | 1 | $9.48 | [5.5 × 2.5 mm male DC pigtails](https://www.amazon.com/dp/B0GH19471G) | Hub DC plug |
| P7 | 1 | $14.99 | [12 V USB outlet](https://www.amazon.com/dp/B0CTD84F3P) | Spare USB power |
| P8 | 1 | $13.71 | [2-pin electrical connector](https://www.amazon.com/dp/B09MF51CW6) | Vehicle input |
| P9 | 1 | $9 | [Power cord](https://www.amazon.com/dp/B072LPBVP7) | Mains input |
| P10 | 1 | $15.59 | [12 AWG cigarette-lighter plug cable, 10 ft](https://www.amazon.com/dp/B0B2FB7BY3) | Vehicle input |
| P11 | 1 | $6.99 | [IEC 320 C14 panel-mount inlet](https://www.amazon.com/dp/B081C32LWG) | Mains input |
| P12 | 2 | $11 | [5.5 × 2.1 mm male DC pigtails](https://www.amazon.com/dp/B08SJM2G52) | GPSDO and distribution amp DC plugs |

## Mounting

| ID | Qty | Unit | Part |
|---|---|---|---|
| S1 | 1 | $9 | [M2.5 × 25 mm screws](https://www.amazon.com/dp/B0D7S1C4HB) |
| S2 | 1 | $8 | [M3 × 50 mm screws](https://www.amazon.com/dp/B0CG2B54ZG) |
| S3 | 1 | $8 | [M3 × 70 mm screws](https://www.amazon.com/dp/B0CG2C1HXJ) |
| S4 | 1 | $9 | [M3 × 90 mm screws](https://www.amazon.com/dp/B0D5LTQ28H) |
| S5 | 1 | $13 | [M2.3 × 8 mm self-tapping screws](https://www.amazon.com/dp/B0BM47WKNL), for the feet |

The base plate, its feet, the radio braces and the bias-tee plate are 3D printed; see [the STL files](../hardware/3d-print/README.md). Filament is not in the totals.

## Totals

| Group | Cost |
|---|---|
| Radio, RF and clock | $1,675 |
| RF cables and connectors | $197 |
| USB chain (incl. SSD $372 and enclosure $156) | $700 |
| Power | $189 |
| Mounting | $47 |
| **Total, excluding the laptop** | **$2,808** |

Not included: a laptop with two Thunderbolt 4 / USB4 ports (tested on an Apple Silicon MacBook Air).
