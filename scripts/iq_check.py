#!/usr/bin/env python3
"""
iq_check.py — pre-flight QC and analysis for b200_coherent.py captures

Answers the questions that matter before (and after) a drive test:

  1. INTEGRITY   Did every sample make it to disk? Does file size match the
                 sidecar's claimed sample count? Do both legs cover the same
                 wall-clock span?
  2. LEVELS      Are ADC levels healthy across the WHOLE file? (b200_coherent.py
                 only measures the first chunk -- a gain problem, an antenna
                 that came loose, or a clipping episode 20 minutes in would be
                 invisible until now.)
  3. SPECTRUM    Does the captured band look like a GNSS band -- antenna filter
                 shape present, DC/LO spur where the frequency plan says it
                 should be, no narrowband interferers?
  4. SATELLITES  Does the L1 leg contain REAL, ACQUIRABLE GPS satellites?
                 Runs an actual FFT-based C/A acquisition search. This is the
                 only check that proves the recording is usable GNSS data
                 rather than well-formed noise.

Usage
-----
  # analyse a capture directory (reads run.json for all parameters)
  python3 iq_check.py --load /Volumes/GNSS-DATA/drive1

  # ...including the GPS acquisition search (slower, ~10-30 s)
  python3 iq_check.py --load /Volumes/GNSS-DATA/drive1 --acquire

  # a single file, no sidecar
  python3 iq_check.py --file L1.sc16 --rate 24e6 --freq 1578.5e6 --fmt sc16 --acquire

Reads only sampled windows via memmap -- safe on a 500 GB file. numpy only.
"""

import argparse
import json
import os
import sys

import numpy as np

# raw element dtype, bytes per complex sample, full-scale magnitude
FMT_INFO = {"sc16": (np.int16, 4, 32767.0),
            "sc8":  (np.int8,  2, 127.0)}

# GNSS signals we might expect to see, with main-lobe half-bandwidth.
# (name, center Hz, half-BW Hz)
GNSS_SIGNALS = [
    ("GPS L1 C/A",  1575.42e6,  1.023e6),
    ("Galileo E1",  1575.42e6,  7.16e6),
    ("BeiDou B1I",  1561.098e6, 2.046e6),
    ("GLONASS L1",  1601.72e6,  3.66e6),
    ("GPS L2C",     1227.60e6,  1.023e6),
    ("Galileo E5b", 1207.14e6, 10.23e6),
    ("BeiDou B2I",  1207.14e6,  2.046e6),
    ("GLONASS L2",  1245.78e6,  2.85e6),
]

GPS_L1_HZ = 1575.42e6
CA_CHIP_RATE = 1.023e6
CA_CODE_LEN = 1023

# G2 phase-select taps per PRN (IS-GPS-200), 1-indexed register stages
G2_TAPS = {
    1: (2, 6),   2: (3, 7),   3: (4, 8),   4: (5, 9),   5: (1, 9),
    6: (2, 10),  7: (1, 8),   8: (2, 9),   9: (3, 10), 10: (2, 3),
    11: (3, 4), 12: (5, 6),  13: (6, 7),  14: (7, 8),  15: (8, 9),
    16: (9, 10), 17: (1, 4), 18: (2, 5),  19: (3, 6),  20: (4, 7),
    21: (5, 8), 22: (6, 9),  23: (1, 3),  24: (4, 6),  25: (5, 7),
    26: (6, 8), 27: (7, 9),  28: (8, 10), 29: (1, 6),  30: (2, 7),
    31: (3, 8), 32: (4, 9),
}

findings = []          # (severity, text)


def note(sev, text):
    findings.append((sev, text))
    tag = {"PASS": "  ok ", "WARN": " WARN", "FAIL": " FAIL", "INFO": " info"}[sev]
    print(f"   [{tag}] {text}")


def db(x):
    return 20.0 * np.log10(max(float(x), 1e-12))


# ── I/O ──────────────────────────────────────────────────────────────────────
def open_leg(path, fmt):
    raw_dtype, bps, fs_mag = FMT_INFO[fmt]
    # Whole samples only: memmap refuses an empty file, and one whose size is
    # not a multiple of the element, instead of letting us report it.
    n_elem = os.path.getsize(path) // bps * 2
    if not n_elem:
        return np.empty(0, dtype=raw_dtype), 0, raw_dtype, bps, fs_mag
    mm = np.memmap(path, dtype=raw_dtype, mode="r", shape=(n_elem,))
    n_complex = len(mm) // 2
    return mm, n_complex, raw_dtype, bps, fs_mag


def read_window(mm, start_complex, n_complex):
    """Return a complex64 window; start/len in complex samples."""
    o = start_complex * 2
    raw = np.asarray(mm[o:o + n_complex * 2], dtype=np.float32)
    if len(raw) < 2:
        return np.zeros(0, dtype=np.complex64)
    raw = raw[: (len(raw) // 2) * 2]
    return (raw[0::2] + 1j * raw[1::2]).astype(np.complex64)


# ── checks ───────────────────────────────────────────────────────────────────
def check_integrity(path, leg_meta, n_complex, bps, fmt, want_s=None):
    print("\n-- integrity --")
    size = os.path.getsize(path)
    note("INFO", f"file {os.path.basename(path)}: {size/1e9:.2f} GB, "
                 f"{n_complex:,} complex samples ({fmt})")
    if size % bps:
        note("WARN", f"file size is not a whole number of {bps}-byte samples "
                     f"({size % bps} trailing bytes) — capture may have been cut mid-sample")

    if leg_meta is None:
        return None

    claimed = leg_meta.get("samples")
    rate = leg_meta.get("rate_sps")
    ovf = leg_meta.get("overflows")

    if claimed is not None:
        if claimed == n_complex:
            note("PASS", f"sample count matches sidecar exactly ({claimed:,})")
        else:
            d = n_complex - claimed
            note("FAIL", f"sample count mismatch: file has {n_complex:,}, sidecar "
                         f"claims {claimed:,} (delta {d:+,}) — file was truncated, "
                         f"still being written, or a write failed silently")

    gaps = leg_meta.get("gaps")
    gap_samples = leg_meta.get("gap_samples", 0)
    if ovf is not None:
        if ovf == 0 and not gaps:
            note("PASS", "sidecar reports 0 overflows — no host-side sample loss")
        elif gaps is not None:
            # recorded by a build that zero-fills: timeline is intact
            pct = 100.0 * gap_samples / max(n_complex, 1)
            note("WARN", f"{ovf} overflow event(s), {len(gaps)} gap(s) totalling "
                         f"{gap_samples:,} samples ({gap_samples/rate*1e3:.2f} ms, "
                         f"{pct:.6f}% of the capture) were ZERO-FILLED — the time base "
                         f"is intact and every later sample is still at its correct "
                         f"position. Treat the filled spans as dead air and mask them.")
            for g in gaps[:5]:
                note("INFO", f"  gap at sample {g['at_sample']:,} "
                             f"(t+{g['at_sample']/rate:.3f} s): {g['n_samples']:,} samples "
                             f"({g['n_samples']/rate*1e3:.2f} ms)")
            if len(gaps) > 5:
                note("INFO", f"  ... and {len(gaps)-5} more (full list in run.json)")
        else:
            note("WARN", f"sidecar reports {ovf} overflow event(s): samples were "
                         f"DROPPED at those instants. This capture predates zero-fill, "
                         f"so the file is contiguous and every dropped sample shifts all "
                         f"later data EARLIER in time — pseudorange/carrier phase after "
                         f"the first drop are compromised. Re-record with the current "
                         f"build if this matters.")
    elif gaps:
        note("WARN", f"{len(gaps)} zero-filled gap(s), {gap_samples:,} samples total")

    if rate and want_s:
        want = int(rate * want_s)
        if n_complex < want - 1:
            note("FAIL", f"file is short: {n_complex/rate:.3f} s of the "
                         f"{want_s:g} s requested")

    if rate:
        dur = n_complex / rate
        note("INFO", f"duration {dur:.3f} s at {rate/1e6:g} Msps")
        return dur
    return None


def check_levels(mm, n_complex, fs_mag, n_windows, win):
    print("\n-- levels (across the whole file, not just the start) --")
    if n_complex < win:
        win = max(1024, n_complex)
    starts = np.linspace(0, max(0, n_complex - win), n_windows).astype(np.int64)

    rms_db, peak_db, clip_frac, dead = [], [], [], 0
    dc_i, dc_q, rms_i, rms_q = [], [], [], []
    for s in starts:
        z = read_window(mm, int(s), win)
        if z.size == 0:
            continue
        i, q = z.real, z.imag
        mag = np.abs(z)
        p = np.sqrt(np.mean(i * i + q * q) / 2.0)      # per-component RMS
        rms_db.append(db(p / fs_mag))
        peak_db.append(db(np.max(mag) / fs_mag))
        # Per component: I and Q clip separately, and |I+jQ| can pass full
        # scale with neither of them clipped.
        clip_frac.append(float(np.mean(
            np.maximum(np.abs(i), np.abs(q)) >= fs_mag - 1.0)))
        if np.max(mag) < 1.0:
            dead += 1
        dc_i.append(np.mean(i)); dc_q.append(np.mean(q))
        rms_i.append(np.sqrt(np.mean(i * i))); rms_q.append(np.sqrt(np.mean(q * q)))

    if not rms_db:
        note("FAIL", "could not read any sample windows — file unreadable or empty")
        return
    rms_db = np.array(rms_db); peak_db = np.array(peak_db)
    worst_clip = max(clip_frac)

    note("INFO", f"RMS  min/mean/max: {rms_db.min():6.1f} / {rms_db.mean():6.1f} / "
                 f"{rms_db.max():6.1f} dBFS   ({len(rms_db)} windows x {win:,} samples)")
    note("INFO", f"peak min/mean/max: {peak_db.min():6.1f} / {peak_db.mean():6.1f} / "
                 f"{peak_db.max():6.1f} dBFS")

    # absolute level
    if rms_db.mean() < -40:
        note("WARN", f"mean RMS {rms_db.mean():.1f} dBFS is very low — quantisation "
                     f"noise starts to matter; raise gain (or use --autogain)")
    elif rms_db.mean() > -12:
        note("WARN", f"mean RMS {rms_db.mean():.1f} dBFS is hot — little headroom for "
                     f"the level swings a real drive produces")
    else:
        note("PASS", f"mean RMS {rms_db.mean():.1f} dBFS is in the healthy band "
                     f"(-40..-12 dBFS)")

    # clipping
    if worst_clip > 1e-4:
        note("FAIL", f"clipping: up to {worst_clip*100:.3f}% of samples at full scale "
                     f"in one window — reduce gain, this destroys the signal")
    elif worst_clip > 0:
        note("WARN", f"occasional full-scale samples ({worst_clip*100:.5f}% worst "
                     f"window) — near the ceiling, consider 2-3 dB less gain")
    else:
        note("PASS", "no clipping anywhere")

    # stability over time
    spread = rms_db.max() - rms_db.min()
    if spread > 10:
        note("WARN", f"RMS varies {spread:.1f} dB across the file — normal for a drive "
                     f"(gain is fixed, sky changes), but on a static bench capture it "
                     f"suggests a loose connector or an AGC fighting you")
    else:
        note("PASS", f"RMS stable within {spread:.1f} dB across the whole file")

    if dead:
        note("FAIL", f"{dead}/{len(starts)} windows are all-zero — dead ADC, unplugged "
                     f"input, or a hole in the file")

    # DC / IQ balance
    dcm = max(abs(np.mean(dc_i)), abs(np.mean(dc_q))) / fs_mag
    imb = db(np.mean(rms_i)) - db(np.mean(rms_q))
    note("INFO", f"DC offset {db(dcm):.1f} dBFS, I/Q amplitude imbalance {imb:+.2f} dB")
    if db(dcm) > -20:
        note("WARN", f"large DC offset ({db(dcm):.1f} dBFS) = strong LO leakage at the "
                     f"band centre; confirm it lands in a spectral gap, not on a signal")
    if abs(imb) > 1.0:
        note("WARN", f"I/Q imbalance {imb:+.2f} dB — image rejection will suffer")


def classify_spur(freq_hz, mcr, ref_hz=10e6, tol_hz=60e3):
    """Is this spur an internal clock harmonic? Returns a label or None.

    Observed on real captures, every strong non-DC 'interferer' so far has been
    self-generated, landing on an exact integer multiple of one of:
      - the master clock rate   1584 = 33 x 48,  1568 = 28 x 56,  1232 = 22 x 56
      - the 10 MHz reference    1560 = 156 x 10, 1210 = 121 x 10
      - a 25 MHz PHY crystal    1575 = 63 x 25,  1225 = 49 x 25
    25 MHz is the usual USB3/Ethernet PHY reference, so those come from the
    host side (SDR's own USB PHY, drive enclosure) rather than the antenna.
    Telling these apart from real external interference matters because the
    remedy is completely different -- shielding and ferrites vs. hunting a
    transmitter. Bases are checked in order, so a frequency that is a multiple
    of several (e.g. 1200 = 25 x 48 = 48 x 25) is attributed to the first
    match; it is internal either way.
    """
    bases = (("master clock rate", mcr),
             ("10 MHz reference", ref_hz),
             ("25 MHz PHY/USB3 clock", 25e6),
             ("24 MHz USB clock", 24e6))
    for label, base in bases:
        if not base or base <= 0:
            continue
        k = round(freq_hz / base)
        if k >= 1 and abs(freq_hz - k * base) < tol_hz:
            return f"= {k} x {base/1e6:g} MHz ({label})"
    return None


def check_spectrum(mm, n_complex, fs, fc, fs_mag, mcr=None, n_windows=8, nfft=65536):
    print("\n-- spectrum --")
    if n_complex < nfft:
        nfft = 1 << int(np.floor(np.log2(max(n_complex, 1024))))
    starts = np.linspace(0, max(0, n_complex - nfft), n_windows).astype(np.int64)
    w = np.hanning(nfft).astype(np.float32)
    acc = np.zeros(nfft, dtype=np.float64)
    used = 0
    for s in starts:
        z = read_window(mm, int(s), nfft)
        if z.size < nfft:
            continue
        acc += np.abs(np.fft.fftshift(np.fft.fft(z * w))) ** 2
        used += 1
    if not used:
        note("FAIL", "could not compute a spectrum")
        return
    psd = 10 * np.log10(acc / used + 1e-30)
    psd -= psd.max()                                   # normalise to peak = 0 dB
    freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs)) + fc

    lo, hi = fc - fs / 2, fc + fs / 2
    note("INFO", f"captured window {lo/1e6:.2f} – {hi/1e6:.2f} MHz "
                 f"(centre {fc/1e6:.2f}, span {fs/1e6:g} MHz)")

    # ASCII spectrum
    cols = 72
    edges = np.linspace(0, nfft, cols + 1).astype(int)
    bars = [psd[edges[i]:edges[i + 1]].max() for i in range(cols)]
    lo_db, hi_db = min(bars), max(bars)
    rng = max(hi_db - lo_db, 1e-6)
    glyphs = " .:-=+*#%@"
    line = "".join(glyphs[min(len(glyphs) - 1,
                              int((b - lo_db) / rng * (len(glyphs) - 1)))] for b in bars)
    print(f"          {lo/1e6:8.1f} MHz {'':^{cols-22}} {hi/1e6:8.1f} MHz")
    print(f"          |{line}|   ({lo_db:.0f}..{hi_db:.0f} dB rel. peak)")

    # which GNSS signals fall inside, and their band power
    noise_floor = np.median(psd)
    seen = 0
    for name, cen, half in GNSS_SIGNALS:
        if not (lo < cen < hi):
            continue
        seen += 1
        m = (freqs > cen - half) & (freqs < cen + half)
        if not m.any():
            continue
        bp = 10 * np.log10(np.mean(10 ** (psd[m] / 10)) + 1e-30)
        note("INFO", f"{name:<13} @ {cen/1e6:8.3f} MHz: band power {bp - noise_floor:+5.1f} dB "
                     f"rel. median floor")
    if seen == 0:
        note("WARN", "no known GNSS signal centre falls inside this window — check "
                     "--freq / the frequency plan")
    else:
        note("PASS", f"{seen} expected GNSS signal band(s) inside the captured window")

    # NOTE: GNSS signals are BELOW the noise floor; band power ~= floor is
    # normal and expected. What the PSD *can* show is the antenna/filter
    # shape, the LO spur, and any interferer.
    note("INFO", "reminder: GNSS is ~20 dB below thermal noise — a flat band here is "
                 "NORMAL. Use --acquire to prove satellites are actually present.")

    # DC / LO spur
    c = nfft // 2
    guard = max(4, nfft // 4096)
    spur = psd[c - guard:c + guard + 1].max()
    note("INFO", f"DC/LO spur at band centre: {spur - noise_floor:+.1f} dB above median floor")
    if spur - noise_floor > 10:
        for name, cen, half in GNSS_SIGNALS:
            if lo < cen < hi and abs(cen - fc) < half:
                note("WARN", f"the DC/LO spur sits INSIDE {name}'s main lobe "
                             f"(|{(cen-fc)/1e6:+.2f}| MHz from centre) — this is the "
                             f"risk the offset-tuned frequency plan exists to avoid")
                break
        else:
            note("PASS", "DC/LO spur is clear of every expected signal's main lobe "
                         "(the frequency plan is doing its job)")

    # narrowband interference, excluding the DC region
    mask = np.ones(nfft, dtype=bool)
    mask[c - guard * 4:c + guard * 4 + 1] = False
    exc = psd[mask] - noise_floor
    n_spur = int(np.sum(exc > 15))
    if n_spur:
        # only bins that actually clear the threshold (argsort alone would drag
        # in sub-threshold spectral leakage from one strong tone and report it
        # as extra "spurs"), strongest first, capped at 6 distinct tones
        cand = np.where(mask)[0][exc > 15]
        cand = sorted(cand, key=lambda k: -psd[k])[:64]
        # collapse adjacent bins of the same spur, report distinct tones
        seen_f, internal, external = [], 0, 0
        for i in cand:
            if len(seen_f) >= 6:
                break
            f_hz = freqs[i]
            if any(abs(f_hz - s) < 200e3 for s in seen_f):
                continue
            seen_f.append(f_hz)
            lbl = classify_spur(f_hz, mcr)
            if lbl:
                internal += 1
                note("INFO", f"  spur {f_hz/1e6:9.3f} MHz ({psd[i]-noise_floor:+.0f} dB) "
                             f"{lbl} — self-generated, not the RF environment")
            else:
                external += 1
                note("INFO", f"  spur {f_hz/1e6:9.3f} MHz ({psd[i]-noise_floor:+.0f} dB) "
                             f"— not a clock harmonic; external or unidentified")
            # does it sit on a signal we care about -- and does that MATTER?
            # A single CW bin sitting N dB over the per-bin floor is not N dB of
            # harm: the receiver despreads over the whole main lobe, so what
            # counts is the spur against the noise integrated across that
            # bandwidth. Report the resulting effective noise rise instead of
            # implying a strong spur is automatically a problem.
            for name, cen, half in GNSS_SIGNALS:
                if lo < cen < hi and abs(f_hz - cen) < half:
                    bin_hz = fs / nfft
                    n_bins = max(2.0 * half / bin_hz, 1.0)
                    spur_vs_inband = (psd[i] - noise_floor) - 10 * np.log10(n_bins)
                    rise = 10 * np.log10(1.0 + 10 ** (spur_vs_inband / 10.0))
                    if rise < 0.5:
                        note("INFO", f"    ^ inside {name}'s main lobe, but {-spur_vs_inband:.0f} dB "
                                     f"BELOW the noise integrated over its {2*half/1e6:.1f} MHz "
                                     f"bandwidth => ~{rise:.2f} dB effective noise rise. "
                                     f"Negligible after despreading.")
                    else:
                        note("WARN", f"    ^ inside {name}'s main lobe and only "
                                     f"{-spur_vs_inband:+.0f} dB vs. the noise across its "
                                     f"{2*half/1e6:.1f} MHz bandwidth => ~{rise:.1f} dB effective "
                                     f"noise rise. This will measurably degrade {name}.")
        if external:
            note("WARN", f"{external} spur(s) >15 dB above floor are NOT internal clock "
                         f"harmonics — check the RF environment / cabling")
        if internal and not external:
            note("PASS", f"all {internal} strong spur(s) are internal clock harmonics "
                         f"(expected on this hardware); none are external interference")
    else:
        note("PASS", "no narrowband interferers >15 dB above the noise floor")


# ── GPS L1 C/A acquisition ───────────────────────────────────────────────────
def ca_code(prn):
    """1023-chip C/A code as +-1 float32."""
    s1, s2 = G2_TAPS[prn]
    g1 = np.ones(10, dtype=np.int8)
    g2 = np.ones(10, dtype=np.int8)
    out = np.empty(CA_CODE_LEN, dtype=np.int8)
    for i in range(CA_CODE_LEN):
        out[i] = g1[9] ^ g2[s1 - 1] ^ g2[s2 - 1]
        fb1 = g1[2] ^ g1[9]
        fb2 = g2[1] ^ g2[2] ^ g2[5] ^ g2[7] ^ g2[8] ^ g2[9]
        g1[1:] = g1[:-1]; g1[0] = fb1
        g2[1:] = g2[:-1]; g2[0] = fb2
    return (1 - 2 * out.astype(np.float32))


def acquire_gps_l1(mm, n_complex, fs, fc, prns, n_ms=50,
                   dop_max=5000.0, dop_step=500.0, offset_s=1.0, thresh=3.0):
    """FFT-based parallel-code-phase acquisition. Returns list of detections.

    Detection metric is peak/mean of the non-coherently accumulated correlation.
    Signal produces ratio ~= 1 + 10^((C/N0-30)/10), INDEPENDENT of n_ms; the
    noise floor of that ratio shrinks as 1/sqrt(n_ms). So longer accumulation
    buys discrimination, not signal strength. Both defaults below are measured,
    not guessed -- noise-only calibration over all 32 PRNs gave a max ratio of:
        n_ms=12 -> 3.40    n_ms=25 -> 2.45    n_ms=50 -> 1.91
    At 12 ms a 33 dB-Hz satellite (ratio 3.0) is indistinguishable from noise,
    which is why a low threshold there manufactures phantom satellites. At
    n_ms=50 the threshold 3.0 sits ~57% above the measured noise ceiling while
    still catching everything down to ~33-35 dB-Hz. Non-coherent accumulation
    is safe across nav-data bit transitions (each 1 ms block is coherent on its
    own, well inside the 20 ms bit period).
    """
    print("\n-- GPS L1 C/A acquisition --")
    f_nom = GPS_L1_HZ - fc
    if abs(f_nom) > fs / 2:
        # INFO, not WARN. The L2 leg cannot contain GPS L1 by construction, so
        # skipping is correct behaviour rather than a finding. Flagging it made
        # EVERY dual-band capture report "PASS WITH WARNINGS", which trains the
        # reader to skim the warning list — the one place a real problem shows.
        note("INFO", "GPS L1 C/A acquisition does not apply to this leg "
                     f"(1575.42 MHz is outside {(fc-fs/2)/1e6:.1f}-"
                     f"{(fc+fs/2)/1e6:.1f} MHz).")
        print("   [ info] This leg carries the SECOND band (GPS L2C, Galileo "
              "E5b, BeiDou B2I, GLONASS L2).")
        print("   [ info] Those use far longer codes than L1 C/A and are not "
              "acquired here. The L2 leg's")
        print("   [ info] real validation is a receiver's band-2 CARRIER "
              "LOCK on replay")
        print("   [ info] (healthy: 15-20 signals locked on band 2).")
        return []

    spms = fs * 1e-3
    if abs(spms - round(spms)) > 1e-6:
        note("WARN", f"{fs/1e6:g} Msps is not an integer number of samples per 1 ms "
                     f"code period — acquisition needs resampling, skipping")
        return []
    spms = int(round(spms))

    start = int(offset_s * fs)
    if start + spms * n_ms > n_complex:
        start = 0
        n_ms = max(1, min(n_ms, n_complex // spms))
    z = read_window(mm, start, spms * n_ms)
    if z.size < spms * n_ms:
        note("WARN", "not enough samples for acquisition")
        return []
    z = z / (np.std(z) + 1e-12)

    # local code replicas, sampled at fs over exactly one code period
    chip = (np.arange(spms) * (CA_CHIP_RATE / fs)).astype(np.int64) % CA_CODE_LEN
    code_ffts = {p: np.conj(np.fft.fft(ca_code(p)[chip])) for p in prns}

    dops = np.arange(-dop_max, dop_max + dop_step / 2, dop_step)
    t = np.arange(spms, dtype=np.float32) / fs
    blocks = [z[k * spms:(k + 1) * spms] for k in range(n_ms)]

    # pre-FFT each block at each Doppler hypothesis
    print(f"   searching {len(prns)} PRNs x {len(dops)} Doppler bins "
          f"({-dop_max/1e3:g}..{dop_max/1e3:g} kHz) over {n_ms} ms ...")
    block_ffts = []
    for d in dops:
        mix = np.exp(-2j * np.pi * (f_nom + d) * t).astype(np.complex64)
        block_ffts.append([np.fft.fft(b * mix) for b in blocks])

    dets = []
    rejected = []
    for p in prns:
        cf = code_ffts[p]
        best = (0.0, 0.0, 0)
        for di, d in enumerate(dops):
            acc = np.zeros(spms, dtype=np.float64)
            for B in block_ffts[di]:
                acc += np.abs(np.fft.ifft(B * cf)) ** 2
            ratio = acc.max() / (acc.mean() + 1e-30)
            if ratio > best[0]:
                best = (ratio, d, int(acc.argmax()))
        ratio, dop, phase = best
        if ratio >= thresh:
            cn0 = 10 * np.log10(max(ratio - 1.0, 1e-9)) + 30.0
            dets.append({"prn": p, "ratio": ratio, "doppler_hz": dop,
                         "code_phase_samples": phase, "cn0_dbhz": cn0})
        else:
            rejected.append(ratio)

    note("INFO", f"detection threshold peak/mean >= {thresh:.1f} over {n_ms} ms "
                 f"(measured noise ceiling at this length ~1.9; ~33 dB-Hz sensitivity)")
    if rejected:
        note("INFO", f"{len(rejected)} PRN(s) below threshold, highest non-detection "
                     f"{max(rejected):.2f} — a value close to {thresh:.1f} means a "
                     f"marginal satellite may be hiding there; raise --acq-ms to check")
    if dets:
        dets.sort(key=lambda d: -d["cn0_dbhz"])
        for d in dets:
            note("INFO", f"PRN {d['prn']:2d}: C/N0 ~{d['cn0_dbhz']:4.1f} dB-Hz, "
                         f"Doppler {d['doppler_hz']:+6.0f} Hz, "
                         f"code phase {d['code_phase_samples']:6d}, "
                         f"peak/mean {d['ratio']:.1f}")
    if len(dets) >= 4:
        note("PASS", f"{len(dets)} GPS satellites acquired (>=4, the geometric minimum "
                     f"for a 3D fix). This recording contains real, acquirable GNSS "
                     f"signal — note acquisition proves presence, not that a receiver "
                     f"will hold lock and fix; that is the cm-fix bench test's job.")
    elif dets:
        note("WARN", f"only {len(dets)} satellite(s) acquired — fine for an indoor/bench "
                     f"capture, NOT enough for a fix. A real sky-view drive capture "
                     f"should show 6-12.")
    else:
        note("WARN", "no GPS satellites acquired. Expected if the antenna was indoors "
                     "or unpowered; a FAILURE if this was a sky-view capture — check "
                     "antenna bias, cabling, gain, and the frequency plan before driving.")
    return dets


# ── driver ───────────────────────────────────────────────────────────────────
def analyse(path, fmt, rate, freq, leg_meta, args, label, mcr=None, want_s=None):
    print(f"\n{'='*78}\n== {label}: {os.path.basename(path)}\n{'='*78}")
    if not os.path.exists(path):
        note("FAIL", f"file not found: {path}")
        return None
    mm, n_complex, raw_dtype, bps, fs_mag = open_leg(path, fmt)
    if n_complex == 0:
        note("FAIL", "file contains no samples")
        return None

    dur = check_integrity(path, leg_meta, n_complex, bps, fmt, want_s)
    check_levels(mm, n_complex, fs_mag, args.windows, args.window_samples)
    check_spectrum(mm, n_complex, rate, freq, fs_mag, mcr=mcr)
    if args.acquire:
        prns = [int(x) for x in args.prns.split(",")] if args.prns else list(range(1, 33))
        acquire_gps_l1(mm, n_complex, rate, freq, prns,
                       n_ms=args.acq_ms, offset_s=args.acq_offset,
                       thresh=args.acq_threshold)
    return dur


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--load", help="capture directory containing run.json")
    p.add_argument("--file", help="single raw IQ file (needs --rate/--freq/--fmt)")
    p.add_argument("--rate", type=float, help="sample rate, sps (with --file)")
    p.add_argument("--freq", type=float, help="centre frequency, Hz (with --file)")
    p.add_argument("--fmt", choices=list(FMT_INFO), default="sc16")
    p.add_argument("--windows", type=int, default=64,
                   help="number of sample windows for level stats (default 64)")
    p.add_argument("--window-samples", type=int, default=262144, dest="window_samples",
                   help="complex samples per level window (default 262144)")
    p.add_argument("--acquire", action="store_true",
                   help="run GPS L1 C/A acquisition — proves real satellites are present")
    p.add_argument("--acq-ms", type=int, default=50, dest="acq_ms",
                   help="milliseconds to accumulate for acquisition (default 50; "
                        "longer = lower false-alarm floor, ~linear runtime)")
    p.add_argument("--acq-offset", type=float, default=1.0, dest="acq_offset",
                   help="seconds into the file to start acquisition (default 1.0)")
    p.add_argument("--acq-threshold", type=float, default=3.0, dest="acq_threshold",
                   help="peak/mean detection threshold (default 3.0, calibrated for "
                        "--acq-ms 50; raise it if you shorten the integration)")
    p.add_argument("--prns", help="comma-separated PRNs to search (default 1-32)")
    a = p.parse_args()

    durations = []
    if a.load:
        mpath = os.path.join(a.load, "run.json")
        if not os.path.exists(mpath):
            sys.exit(f"no run.json in {a.load} — use --file with --rate/--freq/--fmt")
        with open(mpath) as f:
            meta = json.load(f)
        print(f"sidecar: {mpath}")
        print(f"  recorded {meta.get('utc_arm')}  fmt={meta.get('fmt')}  "
              f"mcr={meta.get('mcr')}  serials={meta.get('serials')}")
        if meta.get("autogain"):
            print("  gains were chosen by --autogain")
        status = meta.get("status")
        if status == "streaming":
            note("FAIL", "run.json still says 'streaming': the recorder died "
                         "before it finished, so sample and loss counts are missing")
        elif status not in (None, "complete", "fragment"):
            note("FAIL", f"the recorder marked this capture '{status}'")
        # "known_offset_ns" is what captures from older builds call it
        off = meta.get("measured_offset_ns") or meta.get("known_offset_ns")
        if off and abs(off) > 2.0:
            note("FAIL", f"the legs start {off:.0f} ns apart "
                         f"({abs(off)*0.2998:.0f} m of inter-band range bias) — "
                         f"correct this before any dual-frequency use")
        for leg in meta.get("legs", []):
            d = analyse(os.path.join(a.load, leg["file"]), meta["fmt"],
                        leg["rate_sps"], leg["freq_hz"], leg, a, leg["leg"],
                        mcr=meta.get("mcr"), want_s=meta.get("duration_s"))
            if d:
                durations.append((leg["leg"], d))
    elif a.file:
        if not (a.rate and a.freq):
            sys.exit("--file needs --rate and --freq")
        analyse(a.file, a.fmt, a.rate, a.freq, None, a, "leg")
    else:
        sys.exit("need --load <dir> or --file <path>")

    # cross-leg coherence sanity
    if len(durations) == 2:
        print(f"\n{'='*78}\n== cross-leg\n{'='*78}")
        (n0, d0), (n1, d1) = durations
        skew_ms = abs(d0 - d1) * 1e3
        note("INFO", f"{n0} spans {d0:.3f} s, {n1} spans {d1:.3f} s "
                     f"(difference {skew_ms:.3f} ms)")
        if skew_ms < 1.0:
            note("PASS", "both legs cover the same wall-clock span — consistent with a "
                         "coherent dual-band capture")
        else:
            note("WARN", f"legs differ by {skew_ms:.1f} ms of content. With zero-fill "
                         f"and exact-length trim (current build) both legs should land "
                         f"on exactly rate x duration samples, so a difference here "
                         f"means one leg stopped early. On captures made before that "
                         f"change, a few ms of difference is just the ragged stop (each "
                         f"leg overshot by up to one 1 M-sample chunk) and is harmless — "
                         f"the legs still START together, which is what coherence needs.")

    # summary
    print(f"\n{'='*78}")
    n_fail = sum(1 for s, _ in findings if s == "FAIL")
    n_warn = sum(1 for s, _ in findings if s == "WARN")
    if n_fail:
        print(f"VERDICT: FAIL — {n_fail} blocking problem(s), {n_warn} warning(s).")
        for s, t in findings:
            if s == "FAIL":
                print(f"  FAIL: {t}")
    elif n_warn:
        print(f"VERDICT: PASS WITH WARNINGS — {n_warn} item(s) to review:")
        for s, t in findings:
            if s == "WARN":
                print(f"  WARN: {t}")
    else:
        print("VERDICT: PASS — integrity, levels, and spectrum all clean.")
    print(f"{'='*78}")
    sys.exit(1 if n_fail else 0)


if __name__ == "__main__":
    main()
