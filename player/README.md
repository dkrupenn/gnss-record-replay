# Player

**Nothing to run here yet.** The player will send a recording back into a GNSS receiver over coax, so the receiver sees the same sky every time. Part of [gnss-record-replay](../README.md).

Planned:

- **Coherent playback** of the L1 and L2 legs from two radios on one clock.
- **Programmable attenuator** control, to set the level at the receiver.
- **Time-aligned corrections:** each correction message is sent at the offset it originally arrived at.
- **Receiver scoring,** so two runs on the same recording can be compared.

It will read the capture folder the recorder writes; see [Output](../recorder/README.md#output) for the format.

**Over coax only.** Never connect an antenna to a transmitting radio. Re-radiating GNSS signals can disrupt every receiver nearby, aircraft included, and is illegal almost everywhere.
