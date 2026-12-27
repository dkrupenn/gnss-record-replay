#!/bin/bash
# repeat_cmfix.sh — run the SAME run_cmfix.sh command N times, then compare.
#
#   ./repeat_cmfix.sh 40 test7 ~/captures/static
#   ./repeat_cmfix.sh -n 3 40 test7 ~/captures/static --hold 180 --duration 600
#
# Takes run_cmfix.sh's arguments, in any order, plus -n (default 5). Runs become
# <tag>-1 .. <tag>-N, and the batch ends with compare_runs.py over their CSVs:
# the spread of "FIXED after", and whether every fix gave the same position.
#
# WHY REPEAT
#   One run cannot separate a regression from ordinary variance. The same
#   capture at the same level has given 100%, 100% and then 57.9% FIXED-after,
#   with identical RF and corrections. Ambiguity resolution depends on how the
#   cold start goes, so ask "what is the spread", never "what did one run say".
#
# LEFT OUT
#   Runs that run_cmfix.sh calls not valid (an underflow, a lost clock, a run
#   stopped at the signal check) are listed but not compared.
#
# DEFAULTS
#   Without --hold or --duration, adds --hold 180 --duration 600 (not with
#   --rf-only). --duration under 400 s is refused: time to FIXED has reached
#   355 s, so a shorter run records acquisition luck. --soak is refused because
#   it never ends.
#
# EXIT STATUS
#   0  every run completed and the FIXED positions agree (with --rf-only: every
#      run completed)
#   1  stopped early: run_cmfix.sh refused a run or its RF failed
#   2  stopped early: the receiver stopped responding
#   3  every run completed, but FIXED positions disagree (a wrong fix)
#   4  every run completed, but no two fixes could be compared
#   130 interrupted
set -u

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT=${CMFIX_OUT:-/tmp}
N=5
DRY=0
RFONLY=0
DUR=""
HOLD=""
PASS=()     # run_cmfix.sh flags, passed through verbatim
POS=()      # attenuation, tag, capture

usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; }
die() { echo "[rep ] $*"; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    -n|--runs) N=${2:?-n needs a count}; shift 2 ;;
    --runs=*)  N=${1#*=}; shift ;;
    --duration) DUR=${2:?--duration needs a value}; PASS+=("$1" "$2"); shift 2 ;;
    --duration=*) DUR=${1#*=}; PASS+=("$1"); shift ;;
    --hold) HOLD=${2:?--hold needs a value}; PASS+=("$1" "$2"); shift 2 ;;
    --hold=*) HOLD=${1#*=}; PASS+=("$1"); shift ;;
    --min-band2|--serve|--ab|--wirefmt|--receiver)
      PASS+=("$1" "${2:?$1 needs a value}"); shift 2 ;;
    --min-band2=*|--serve=*|--ab=*|--wirefmt=*|--receiver=*) PASS+=("$1"); shift ;;
    --rf-only) RFONLY=1; PASS+=("$1"); shift ;;
    --soak) die "--soak runs until Ctrl-C, so it cannot be repeated" ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) die "unknown option: $1 (see --help)" ;;
    *) POS+=("$1"); shift ;;
  esac
done
[ ${#POS[@]} -eq 3 ] || die "needs <attenuation_dB|manual> <tag> <capture_dir> (see --help)"
case "$N" in ''|0|*[!0-9]*) die "-n must be a whole number of at least 1, got '$N'" ;; esac
ATT=${POS[0]}
TAG=${POS[1]}
CAP=${POS[2]}

if [ "$RFONLY" = 0 ]; then
  if [ -z "$DUR" ] && [ -z "$HOLD" ]; then
    DUR=600; HOLD=180
    PASS+=(--hold 180 --duration 600)
    echo "[rep ] added --hold 180 --duration 600 (neither was given)"
  fi
  case "$DUR" in
    ''|0|*[!0-9]*) ;;           # run_cmfix.sh rejects anything malformed
    *) [ "$DUR" -ge 400 ] || die "REFUSING --duration $DUR: time to FIXED has reached 355 s, so use 400 or more" ;;
  esac
fi

# Validate now: a bad path should fail before the first run, not during it.
if ! PLAN=$("$D/run_cmfix.sh" "$ATT" "$TAG-1" "$CAP" ${PASS[@]+"${PASS[@]}"} \
            --dry-run 2>&1); then
  echo "[rep ] run_cmfix.sh rejected these arguments:"
  printf '%s\n' "$PLAN" | sed 's/^/  /'
  exit 1
fi
printf '%s\n' "$PLAN" | grep "^\[run \]"
echo "[rep ] $N runs of: run_cmfix.sh $ATT $TAG-N $CAP${PASS[*]+ ${PASS[*]}}"
if [ "$DRY" = 1 ]; then
  for i in $(seq 1 "$N"); do echo "[dry ] run $i: tag $TAG-$i"; done
  exit 0
fi
mkdir -p "$OUT" || die "cannot create $OUT"
echo

CSVS=()
LEFTOUT=()
DONE=0
CMP=3
finish() {
  echo "=================================================================="
  echo "[rep ] $DONE of $N run(s) completed${1:+: $1}"
  if [ ${#LEFTOUT[@]} -gt 0 ]; then
    echo "[rep ] left out, not valid: ${LEFTOUT[*]}"
  fi
  if [ ${#CSVS[@]} -gt 0 ]; then
    echo
    python3 "$D/compare_runs.py" "${CSVS[@]}"
    CMP=$?
  fi
}

# Stop our own child by pid; run_cmfix.sh stops the two programs it started.
CHILD=""
# shellcheck disable=SC2329  # invoked by the trap
interrupted() {
  trap '' INT TERM HUP
  echo
  echo "[rep ] interrupted — stopping the current run"
  if [ -n "$CHILD" ]; then
    kill "$CHILD" 2>/dev/null
    for _ in $(seq 1 30); do
      kill -0 "$CHILD" 2>/dev/null || break
      sleep 1
    done
    kill -9 "$CHILD" 2>/dev/null
  fi
  finish interrupted
  exit 130
}
trap interrupted INT TERM HUP

for i in $(seq 1 "$N"); do
  t="$TAG-$i"
  L="$OUT/$t.corr.log"
  O="$OUT/$t.run.log"
  echo "=== [$(date +%H:%M:%S)] run $i/$N -> $t"
  "$D/run_cmfix.sh" "$ATT" "$t" "$CAP" ${PASS[@]+"${PASS[@]}"} > "$O" 2>&1 &
  CHILD=$!
  wait "$CHILD"
  rc=$?
  CHILD=""

  # Every later run would inherit a receiver that stopped answering, and each
  # would log as a clean-looking 0%.
  if [ "$rc" = 2 ]; then
    echo "    THE RECEIVER STOPPED RESPONDING. Unplug and replug its USB cable, then"
    echo "    start again. A level that is too strong can cause this."
    finish "stopped at run $i, dead receiver"
    exit 2
  fi
  if [ "$rc" != 0 ]; then
    echo "    not a measurement (run_cmfix.sh exited $rc):"
    grep -aE "ABORTING|REFUSING|NO RF WAS|RF REPLAY FAILED|FATAL" "$O" | head -4 | sed 's/^/      /'
    echo "    full log: $O"
    finish "stopped at run $i"
    exit 1
  fi

  DONE=$((DONE + 1))
  bad=$(sed -n 's/^\[run \] valid : no, //p' "$O")
  if [ -n "$bad" ]; then LEFTOUT+=("$t")
  elif [ -s "$OUT/$t.csv" ]; then CSVS+=("$OUT/$t.csv"); fi
  after=$(grep -a -m1 "^FIXED after" "$L" | sed -E 's/.*: *([0-9.]+)%.*/\1/')
  ttf=$(grep -a -m1 "^time to FIXED" "$L" | sed -E 's/.*: *//')
  t3d=$(grep -a -m1 "^time to 3D" "$L" | sed -E 's/.*: *//')
  inc=""; grep -qa "INCONCLUSIVE" "$L" && inc="   [INCONCLUSIVE]"
  if [ "$RFONLY" = 1 ]; then
    echo "    time to 3D fix ${t3d:-?}${bad:+   [NOT VALID: $bad]}"
  else
    echo "    FIXED after ${after:-0.0}%   time to FIXED ${ttf:-?}$inc${bad:+   [NOT VALID: $bad]}"
  fi
done

finish ""
case "$CMP" in
  0) exit 0 ;;
  1) exit 3 ;;
  3) [ "$RFONLY" = 1 ] && exit 0; exit 4 ;;
  *) exit 1 ;;
esac
