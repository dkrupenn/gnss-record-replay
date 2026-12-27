#!/bin/bash
# One measurement: replay a capture into a receiver and report the result.
#
# Starts replay_corrections.py FIRST (it cold-starts the receiver, then waits
# for the RF stamp), then the RF replay. With the RF first, the ~35 s cold start
# would run while the signal is already playing, and the opening corrections
# would go out that late, just while the receiver is trying to converge.
set -u

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -n "${UHD_PYTHON:-}" ]; then PYUHD=$UHD_PYTHON
elif [ -x /opt/local/bin/python3.10 ]; then PYUHD=/opt/local/bin/python3.10
else PYUHD=python3; fi
PORT=${CMFIX_PORT:-}
BAUD=${CMFIX_BAUD:-}
IFACE=${CMFIX_IFACE:-USB}
SERIALS=${CMFIX_SERIALS:-}
GAINS=${CMFIX_GAINS:-}
OUT=${CMFIX_OUT:-/tmp}
STAMP="$OUT/cmfix_rf_start.json"
LOCK=${CMFIX_LOCK:-/tmp/cmfix.lock}

usage() {
  cat <<H
Usage:  ./run_cmfix.sh <attenuation_dB|manual> <tag> <capture_dir> [options]

One complete measurement, unattended: sets the attenuator, cold-starts the
receiver, plays the RF and the corrections together, and prints the result.

  export CMFIX_PORT=/dev/cu.usbmodemNNNN CMFIX_SERIALS=AAAA,BBBB
  ./run_cmfix.sh 40 first ~/captures/static --hold 180 --duration 600
  ./run_cmfix.sh 40 sample ~/captures/sample-1min --rf-only

  attenuation    dB for the programmable attenuator, or "manual" when the chain
                 has fixed pads only. A level is right for one TX gain and one
                 set of pads and cables: find yours with atten_sweep.py,
                 starting from the maximum.
  tag            names the output files; letters, digits, . _ -
  capture_dir    directory holding run.json, both legs and corrections.jsonl

  --rf-only      the capture has no corrections: measure the receiver on the
                 RF alone
  --duration N   stop after N seconds instead of playing the whole capture
  --hold N       stop N seconds after the first FIXED, so every run scores the
                 same number of epochs. Use with --duration as the ceiling
  --min-band2 N  stop early if fewer than N band-2 satellites are carrier
                 locked after 60 s (default 8, 0 disables). C/N0 can look
                 normal while this fails
  --receiver R   ublox (default) or nmea, for any receiver sending NMEA
                 4.10/4.11 GGA, GSA and GSV. nmea cannot cold-start or
                 configure the receiver: do both by hand
  --serve [ADDR:]PORT   also serve the corrections as an NTRIP caster, for a
                 device with its own NTRIP client
  --ab LIST      compare attenuator settings in one session, e.g. --ab 28,25:
                 fix once, then alternate and score each dwell. No cold start
  --soak         loop the capture until Ctrl-C and report every lap
  --wirefmt F    sample format over USB, sc8 or sc16 (default: sc8)
  --dry-run      check the arguments and the capture, then stop. Touches no
                 hardware

Environment:
  CMFIX_PORT      the receiver's serial port                    (required)
  CMFIX_SERIALS   the two transmitting radios, L1,L2            (required)
  CMFIX_GAINS     their TX gains in dB (default 89.75,89.75; required with
                  "manual", because then only the gain and the pads protect the
                  receiver)
  CMFIX_IFACE     the u-blox port CMFIX_PORT is wired to: USB, UART1 or UART2
                  (default USB)
  CMFIX_BAUD      baud rate, for a UART
  CMFIX_RECEIVER, CMFIX_MIN_BAND2   defaults for the options above
  CMFIX_OUT       directory for the output files (default /tmp)
  UHD_PYTHON      the Python that has the uhd module (now: $PYUHD)

Output files:
  <tag>.corr.log  progress and summary
  <tag>.csv       one row per epoch, for compare_runs.py
  <tag>.rf.log    the RF replay: underflows, clock locks

In the summary, compare runs by "FIXED after": the share of time the fix held
once it was reached.

The last lines say "valid : yes", or why the numbers above them measure the rig
or nothing at all, instead of the receiver.

Exit status: 0 the run completed, 1 it did not (refused, or the RF failed), 2 the
receiver stopped responding, 130 interrupted.
H
}

die() { echo "[run ] $*"; exit 1; }

if [ $# -lt 1 ]; then usage; exit 1; fi

DUR=0
HOLD=0
AB=""
MINB2=${CMFIX_MIN_BAND2:-}
SERVE=""
WIREFMT=""
RECEIVER=${CMFIX_RECEIVER:-ublox}
SOAK=0
DRY=0
RFONLY=0
POS=()
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --duration) DUR=${2:?--duration needs a value}; shift 2 ;;
    --duration=*) DUR=${1#*=}; shift ;;
    --hold) HOLD=${2:?--hold needs a value}; shift 2 ;;
    --hold=*) HOLD=${1#*=}; shift ;;
    --min-band2) MINB2=${2:?--min-band2 needs a value}; shift 2 ;;
    --min-band2=*) MINB2=${1#*=}; shift ;;
    --serve) SERVE=${2:?--serve needs [ADDR:]PORT}; shift 2 ;;
    --serve=*) SERVE=${1#*=}; shift ;;
    --wirefmt) WIREFMT=${2:?--wirefmt needs sc16 or sc8}; shift 2 ;;
    --wirefmt=*) WIREFMT=${1#*=}; shift ;;
    --ab) AB=${2:?--ab needs a list, e.g. 28,25}; shift 2 ;;
    --ab=*) AB=${1#*=}; shift ;;
    --receiver) RECEIVER=${2:?--receiver needs ublox or nmea}; shift 2 ;;
    --receiver=*) RECEIVER=${1#*=}; shift ;;
    --soak) SOAK=1; shift ;;
    --rf-only) RFONLY=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -*) die "unknown option: $1 (see --help)" ;;
    *) POS+=("$1"); shift ;;
  esac
done
[ ${#POS[@]} -eq 3 ] || die "needs <attenuation_dB|manual> <tag> <capture_dir> (see --help)"
ATT=${POS[0]}
TAG=${POS[1]}
CAP=${POS[2]%/}

whole() { case "$2" in ''|*[!0-9]*) die "$1 must be a whole number, got '$2'" ;; esac; }
whole --duration "$DUR"
whole --hold "$HOLD"
# A capture without corrections is often too short for the band-2 check.
if [ -z "$MINB2" ]; then if [ "$RFONLY" = 1 ]; then MINB2=0; else MINB2=8; fi; fi
whole --min-band2 "$MINB2"
case "$ATT" in
  manual) ;;
  *[!0-9.]*|''|.|*.*.*) die "attenuation must be a number of dB or 'manual', got '$ATT'" ;;
esac
case "$TAG" in *[!A-Za-z0-9._-]*|'') die "tag may hold letters, digits, . _ - only, got '$TAG'" ;; esac
case "$WIREFMT" in ""|sc16|sc8) ;; *) die "--wirefmt must be sc16 or sc8, got '$WIREFMT'" ;; esac
case "$RECEIVER" in ublox|nmea) ;; *) die "--receiver must be ublox or nmea, got '$RECEIVER'" ;; esac
case "$IFACE" in USB|UART1|UART2) ;; *) die "CMFIX_IFACE must be USB, UART1 or UART2, got '$IFACE'" ;; esac
[ -z "$AB" ] || [ "$SOAK" = 0 ] || die "--ab and --soak cannot be combined"
[ -z "$AB" ] || [ "$RFONLY" = 0 ] || die "--ab compares how a fix holds, so it needs corrections"
[ -z "$AB" ] || [ "$ATT" != manual ] || die "--ab needs a programmable attenuator"
[ -z "$SERVE" ] || [ "$RFONLY" = 0 ] || die "--serve has nothing to serve with --rf-only"
[ -n "$PORT" ] || die "set CMFIX_PORT to the receiver's serial port"
[ -n "$SERIALS" ] || die "set CMFIX_SERIALS to the two radios' serials, L1,L2 (uhd_find_devices lists them)"
if [ -z "$GAINS" ]; then
  [ "$ATT" != manual ] || die "with 'manual', set CMFIX_GAINS: nothing else limits the level at the receiver"
  GAINS=89.75,89.75
fi

# ---- check the capture before spending ten minutes on it ------------------
[ -d "$CAP" ] || die "no such capture directory: $CAP"
[ -f "$CAP/run.json" ] || die "$CAP has no run.json"
if [ "$RFONLY" = 0 ] && [ ! -f "$CAP/corrections.jsonl" ]; then
  die "$CAP has no corrections.jsonl. Use --rf-only to measure on the RF alone"
fi
python3 - "$CAP" "$RFONLY" <<'PY' || exit 1
import json, os, sys
cap, rf_only = sys.argv[1], sys.argv[2] == "1"
bad = []
try:
    m = json.load(open(os.path.join(cap, "run.json")))
    legs, bps = m["legs"], {"sc16": 4, "sc8": 2}[m["fmt"]]
    print(f"[run ] capture : {os.path.basename(cap)}")
    print("[run ] plan    : " + " + ".join(
        f"{l['freq_hz']/1e6:.1f} MHz @ {l['rate_sps']/1e6:g} Msps" for l in legs)
        + f"  {m['fmt']}")
    secs = []
    for l in legs:
        p = os.path.join(cap, l["file"])
        if not os.path.exists(p):
            bad.append(f"missing leg file {l['file']}")
            continue
        want, have = l.get("samples") or 0, os.path.getsize(p) // bps
        secs.append(have / l["rate_sps"])
        if have < want:
            print(f"[run ] WARNING: {l['leg']} holds {have/l['rate_sps']:.0f} of "
                  f"{want/l['rate_sps']:.0f} s, so the replay ends early")
except (OSError, ValueError, KeyError, TypeError) as exc:
    sys.exit(f"[run ] cannot use {cap}/run.json: {type(exc).__name__}: {exc}")
if len(legs) != 2:
    bad.append(f"needs two legs, run.json has {len(legs)}")
off = m.get("measured_offset_ns") or 0
if abs(off) > 2.0:                            # one sample at 56 Msps is 17.86 ns
    bad.append(f"the legs were recorded {off:.1f} ns apart, "
               f"{abs(off)*0.2998:.0f} m of range bias: no receiver can fix on it")
c = m.get("corrections") or {}
line = f"[run ] length  : {min(secs):.0f} s" if secs else "[run ] length  : ?"
if rf_only:
    line += ", RF only"
else:
    line += f", {c.get('chunks', '?')} corrections, {c.get('format', '?')}"
    if not os.path.getsize(os.path.join(cap, "corrections.jsonl")):
        bad.append("corrections.jsonl is empty")
print(line)
for b in bad:
    print(f"[run ] REFUSING: {b}")
sys.exit(1 if bad else 0)
PY

# Time to FIXED has ranged 60-355 s, so a --duration not comfortably longer
# than --hold plus that ends the run before the hold can be satisfied.
if [ "$HOLD" != 0 ] && [ "$DUR" != 0 ] && [ "$DUR" -lt $((HOLD + 60)) ]; then
  echo "[run ] WARNING: --duration $DUR leaves no room for a fix plus --hold $HOLD."
  echo "[run ]          Time to FIXED has ranged 60-355 s: use --duration $((HOLD + 400)) or more"
fi

if [ "$DRY" = 1 ]; then
  echo "[dry ] atten=$ATT gains=$GAINS tag=$TAG capture=$CAP"
  echo "[dry ] duration=$DUR hold=$HOLD ab=${AB:-none} soak=$SOAK rf_only=$RFONLY min_band2=$MINB2"
  echo "[dry ] port=$PORT iface=$IFACE receiver=$RECEIVER serials=$SERIALS"
  echo "[dry ] serve=${SERVE:-none} wirefmt=${WIREFMT:-default} out=$OUT"
  exit 0
fi

# Imports uhd and the recorder's radio code, and touches no radio.
if ! ERR=$("$PYUHD" "$D/b200_replay.py" --help 2>&1 >/dev/null); then
  echo "[run ] $PYUHD cannot run b200_replay.py:"
  printf '%s\n' "$ERR" | tail -3 | sed 's/^/[run ]   /'
  die "set UHD_PYTHON to the Python that has the uhd module"
fi
mkdir -p "$OUT" || die "cannot create $OUT"

# One measurement at a time: they share the radios, the receiver, the
# attenuator and the stamp file. noclobber makes taking the lock atomic.
take_lock() { ( set -C; echo $$ > "$LOCK" ) 2>/dev/null; }
if ! take_lock; then
  OTHER=$(cat "$LOCK" 2>/dev/null)
  if [ -n "$OTHER" ] && ps -o command= -p "$OTHER" 2>/dev/null | grep -q run_cmfix; then
    die "REFUSING: another measurement is running (pid $OTHER). Wait for it, or: kill $OTHER"
  fi
  echo "[run ] clearing a stale lock from pid ${OTHER:-?}"
  rm -f "$LOCK"
  take_lock || die "cannot take the lock $LOCK"
fi

# Only what holds this run's radios or its receiver port, never the recorder or
# a measurement on other hardware.
RFPAT="b200_replay\.py .*--serials[ =]$SERIALS( |\$)"
CORRPAT="replay_corrections\.py .*--port[ =]$PORT( |\$)"

RF=""
CORR=""
MEASURING=0
STOPPED=0

gone() {        # gone PID SECONDS: wait for a process to exit
  local i=0
  while [ "$i" -lt $(($2 * 2)) ]; do
    kill -0 "$1" 2>/dev/null || return 0
    sleep 0.5
    i=$((i + 1))
  done
  return 1
}

# The radios stay open until the replay has really exited, and opening them
# before that fails with "No devices found".
stop_rf() {
  [ -n "$RF" ] || return 0
  kill "$RF" 2>/dev/null
  gone "$RF" 15 || kill -9 "$RF" 2>/dev/null
}

# shellcheck disable=SC2329  # invoked by the EXIT trap
cleanup() {
  [ -n "$CORR" ] && kill "$CORR" 2>/dev/null
  stop_rf
  rm -f "$LOCK"
}
trap cleanup EXIT

# bash starts background jobs in a script with Ctrl-C ignored, so only this
# script sees it. Stop the measurement through SIGTERM, on which it still writes
# its summary and CSV, then carry on to print the result.
# shellcheck disable=SC2329  # invoked by the traps below
interrupted() {
  trap '' INT TERM HUP       # a second Ctrl-C must not cut the cleanup short
  STOPPED=$1
  echo
  echo "[run ] interrupted — stopping"
  if [ -n "$CORR" ]; then
    kill "$CORR" 2>/dev/null
    gone "$CORR" 8 || kill -9 "$CORR" 2>/dev/null
  fi
  [ "$MEASURING" = 1 ] || exit "$STOPPED"
}
trap 'interrupted 130' INT
trap 'interrupted 143' TERM
trap 'interrupted 129' HUP     # the terminal or the ssh session closed

# ---- clear leftovers from an interrupted run -------------------------------
# A USB serial port has one reader at a time: two of them each get part of
# every message, and the receiver never seems to fix.
for pat in "$RFPAT" "$CORRPAT"; do
  pgrep -f "$pat" >/dev/null 2>&1 || continue
  echo "[run ] stopping a leftover process:"
  pgrep -fl "$pat" | cut -c1-100 | sed 's/^/[run ]   /'
  pkill -f "$pat" 2>/dev/null
  for _ in $(seq 1 20); do
    pgrep -f "$pat" >/dev/null 2>&1 || break
    sleep 1
  done
  if pgrep -f "$pat" >/dev/null 2>&1; then
    die "REFUSING: it did not stop. End it by hand first"
  fi
done

# ---- set the level ---------------------------------------------------------
if [ "$ATT" = manual ]; then
  echo "[run ] level   : fixed pads, TX gain $GAINS dB"
else
  # Transmitting at whatever level the attenuator was left at could overload the
  # receiver, and the result would be filed under the wrong setting.
  if ! NOW=$(python3 "$D/rudat.py" set "$ATT" 2>&1); then
    printf '%s\n' "$NOW" | sed 's/^/[run ]   /'
    die "REFUSING to transmit: the attenuator is not at $ATT dB"
  fi
  echo "[run ] level   : attenuator $NOW dB, TX gain $GAINS dB"
fi

# Keep the logs of an earlier run with the same tag.
for f in "$OUT/$TAG.corr.log" "$OUT/$TAG.csv" "$OUT/$TAG.rf.log"; do
  [ -e "$f" ] || continue
  when=$(date -r "$f" +%Y%m%d-%H%M%S 2>/dev/null || date +%Y%m%d-%H%M%S)
  mv "$f" "$f.$when" && echo "[run ] kept the previous $(basename "$f") as $(basename "$f").$when"
done
rm -f "$STAMP"

# ---- the measurement side --------------------------------------------------
CARGS=(--load "$CAP" --port "$PORT" --iface "$IFACE" --receiver "$RECEIVER"
       --stamp "$STAMP" --configure --log "$OUT/$TAG.csv" --min-band2 "$MINB2")
[ -n "$BAUD" ] && CARGS+=(--baud "$BAUD")
[ -n "$SERVE" ] && CARGS+=(--serve "$SERVE")
[ "$ATT" = manual ] && CARGS+=(--no-attenuator)
[ "$RFONLY" = 1 ] && CARGS+=(--no-corrections)
RFREP=1
if [ -n "$AB" ]; then
  # Fix once, then alternate: a cold start per setting would be wasted.
  CARGS+=(--ab "$AB" --repeat 0)
  RFREP=0
elif [ "$SOAK" = 1 ]; then
  CARGS+=(--cold-start --soak)
  RFREP=0
else
  CARGS+=(--cold-start --duration "$DUR" --hold "$HOLD")
fi
python3 -u "$D/replay_corrections.py" "${CARGS[@]}" > "$OUT/$TAG.corr.log" 2>&1 &
CORR=$!
echo "[run ] receiver: preparing, about 40 s (pid $CORR)"

show_corr() { tr '\r' '\n' < "$OUT/$TAG.corr.log" | grep -v '^$' | tail -12 | sed 's/^/[run ]   /'; }
show_rf() { tr '\r' '\n' < "$OUT/$TAG.rf.log" | grep -v '^$' | tail -14 | sed 's/^/[run ]   /'; }

READY=0
for _ in $(seq 1 150); do
  if grep -qaF "waiting for $STAMP" "$OUT/$TAG.corr.log"; then READY=1; break; fi
  if ! kill -0 "$CORR" 2>/dev/null; then
    wait "$CORR"; rc=$?
    CORR=""
    echo "[run ] ABORTING: the receiver side stopped before the RF started:"
    show_corr
    [ "$rc" = 2 ] && exit 2
    exit 1
  fi
  sleep 1
done
if [ "$READY" = 0 ]; then
  echo "[run ] ABORTING: the receiver was not ready after 150 s:"
  show_corr
  exit 1
fi

# ---- the RF side -----------------------------------------------------------
"$PYUHD" -u "$D/b200_replay.py" --serials "$SERIALS" --load "$CAP" \
  --gains "$GAINS" --repeat "$RFREP" --stamp "$STAMP" \
  ${WIREFMT:+--wirefmt "$WIREFMT"} > "$OUT/$TAG.rf.log" 2>&1 &
RF=$!
# Without this the shell prints "Terminated" into the result block.
disown "$RF" 2>/dev/null
echo "[run ] RF      : opening the radios (pid $RF)"
for _ in $(seq 1 180); do
  [ -s "$STAMP" ] && break
  kill -0 "$RF" 2>/dev/null || break
  sleep 1
done
if [ ! -s "$STAMP" ]; then
  echo "[run ] ABORTING: the RF replay did not start:"
  show_rf
  exit 1
fi
echo "[run ] RF      : armed, both legs on one start time"
if [ "$SOAK" = 1 ]; then echo "[run ] looping until Ctrl-C"; fi
MEASURING=1

# A replay that ended on an error, as opposed to one that played to its end.
rf_failed() {
  kill -0 "$RF" 2>/dev/null && return 1
  grep -qa "^\[tx\] done" "$OUT/$TAG.rf.log" || return 0
  grep -a "FATAL" "$OUT/$TAG.rf.log" | grep -qv "underflowed"
}

HB=${CMFIX_HEARTBEAT:-15}
RFDIED=0
while kill -0 "$CORR" 2>/dev/null; do
  # `wait` returns at once on a signal; a foreground sleep would delay the trap.
  sleep "$HB" &
  SLP=$!
  wait "$SLP" 2>/dev/null
  kill "$SLP" 2>/dev/null
  kill -0 "$CORR" 2>/dev/null || break
  if rf_failed; then
    echo "[run ] the RF replay stopped with an error — ending the measurement"
    RFDIED=1
    kill "$CORR" 2>/dev/null
    gone "$CORR" 8 || kill -9 "$CORR" 2>/dev/null
    break
  fi
  line=$(grep -aE "^ +[0-9]+\.[0-9]s" "$OUT/$TAG.corr.log" | tail -1)
  [ -n "$line" ] && printf '%s\n' "$line" \
    | awk '{printf "  t=%-8s fix=%-7s carr=%-6s band %-7s cor %s\n", $1,$3,$4,$5,$7}'
done
wait "$CORR"
CRC=$?
CORR=""
rf_failed && RFDIED=1
stop_rf
RF=""

echo
echo "==== RESULT: $TAG at $ATT$([ "$ATT" = manual ] || echo " dB"), $(basename "$CAP") ===="
if grep -qa '^======' "$OUT/$TAG.corr.log"; then
  sed -n '/^======/,$p' "$OUT/$TAG.corr.log"
else
  echo "no summary was written:"
  show_corr
fi
echo
echo "[run ] RF health:"
# The progress line is rewritten with \r, so split on it before searching.
RFT=$(tr '\r' '\n' < "$OUT/$TAG.rf.log")
TXN=$(printf '%s\n' "$RFT" | grep -c "^\[tx\] t+")
BAD=$(printf '%s\n' "$RFT" | grep -vE "radio underflow|underflowed" \
      | grep -E "Traceback|Error:|FATAL|\[ERROR\]|_locked went False" | tail -4
      printf '%s\n' "$RFT" | grep "starved" | grep -v "starved 0/0" | tail -1)
# An underflow inside the measurement leaves the legs out of step for the rest
# of the run, so everything after it measures the rig, not the receiver. One
# after the measurement ended cannot touch the result. RF time starts a few
# seconds after the monitor's, hence the margin.
RUNLEN=$(grep -a -m1 "^run length" "$OUT/$TAG.corr.log" | grep -oE "[0-9]+" | head -1)
UFSUM=$(printf '%s\n' "$RFT" | awk -v L="${RUNLEN:-0}" '
      /radio underflow [0-9]+ on L[12] at t\+/ {
        leg = $6; t = $8; sub(/^t\+/, "", t); sub(/s$/, "", t); t += 0
        if (L > 0 && t > L) { late++; next }
        n[leg]++; if (!(leg in first)) first[leg] = t }
      END {
        for (leg in n) s = s sprintf("%s%s at t+%.1fs (%s%d events)",
              (s ? ", " : ""), leg, first[leg], (n[leg] >= 200 ? ">=" : ""), n[leg])
        if (s != "") print "IN " s
        if (late) print "LATE " late
      }')
UFIN=$(printf '%s\n' "$UFSUM" | sed -n 's/^IN //p')
UFLATE=$(printf '%s\n' "$UFSUM" | sed -n 's/^LATE //p')
INVALID=0
if [ "$TXN" -eq 0 ]; then
  INVALID=1
  echo "[run ]   NO RF WAS TRANSMITTED, so the result above is not a measurement:"
  show_rf
else
  if [ -n "$UFIN" ]; then
    echo "[run ]   RADIO UNDERFLOW inside the measurement: $UFIN"
    echo "[run ]   The legs are out of step from there on, so the result measures the rig,"
    echo "[run ]   not the receiver. Close other programs, and give each radio its own USB port."
  fi
  if [ -n "$BAD" ]; then
    printf '%s\n' "$BAD" | sed 's/^/[run ]   /'
  elif [ -z "$UFIN" ]; then
    echo "[run ]   clean: no underflows, no starvation, clocks locked"
  fi
  [ -n "$UFLATE" ] && echo "[run ]   ($UFLATE underflow event(s) after the measurement ended: no effect)"
fi
if [ "$RFDIED" = 1 ]; then
  INVALID=1
  echo "[run ]   THE RF REPLAY FAILED during the run, so this is not a measurement"
fi
# One line for a reader, and for repeat_cmfix.sh and sweep_level.sh, which leave
# out the runs it rejects.
WHY=""
because() { WHY="$WHY${WHY:+, }$1"; }
[ "$TXN" -eq 0 ] && because "no RF"
[ "$RFDIED" = 1 ] && because "the RF replay failed"
[ -n "$UFIN" ] && because "radio underflow"
printf '%s\n' "$RFT" | grep -q "_locked went False" && because "a radio lost its clock or LO lock"
grep -qa "^\[dead\]" "$OUT/$TAG.corr.log" && because "the receiver stopped responding"
grep -qa "^VERDICT: stopped early" "$OUT/$TAG.corr.log" && because "stopped at the signal check"
[ "$STOPPED" != 0 ] && because "interrupted"
echo "[run ] valid : ${WHY:+no, }${WHY:-yes}"
echo "[run ] files: $OUT/$TAG.corr.log  $OUT/$TAG.csv  $OUT/$TAG.rf.log"
[ "$STOPPED" != 0 ] && exit "$STOPPED"
[ "$CRC" = 2 ] && exit 2
if [ "$INVALID" = 1 ] || [ "$CRC" != 0 ]; then exit 1; fi
exit 0
