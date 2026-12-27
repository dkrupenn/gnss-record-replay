#!/bin/bash
# sweep_level.sh — find the attenuator setting at which the fix holds best.
#
#   ./sweep_level.sh --settings 31,28,25 --capture ~/captures/static
#
# atten_sweep.py is the fast way to a starting point. It cannot say whether a
# fix HOLDS, and C/N0 does not say so either: on the reference rig a setting
# with 2.5 dB higher C/N0 held FIXED 1.5% of the time against 25-36%. This runs
# complete cold-start measurements at each setting and ranks them by "FIXED
# after", the share of time the fix held once it was reached.
#
# OPTIONS
#   --settings LIST   attenuations in dB, comma separated         (required)
#   --capture DIR     capture to replay, with corrections         (required)
#   --reps N          runs per setting                            (default 2)
#   --hold SEC        stop this long after the first FIXED        (default 180)
#   --duration SEC    ceiling for runs that never fix             (default 600)
#   --tag NAME        prefix of the output files                  (default sweep)
#   --dry-run         print the run order, then stop
#
# ORDER
#   Settings run from the weakest signal to the strongest, because a level that
#   overloads the receiver can hang it for the runs after it. The whole list is
#   repeated, rather than each setting, so slow drift is shared by all of them.
#
# REPEATS
#   Repeated runs at one setting have differed by 11 points and more, so one run
#   per setting cannot rank settings that are close.
#
# LEFT OUT
#   Runs that run_cmfix.sh calls not valid (an underflow, a lost clock, a run
#   stopped at the signal check) are listed but not ranked.
#
# EXIT STATUS
#   0 swept, 1 refused or a run was not a measurement, 2 the receiver stopped
#   responding, 130 interrupted.
set -u

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT=${CMFIX_OUT:-/tmp}
SETTINGS=""
REPS=2
DUR=600
HOLD=180
CAP=""
TAG=sweep
DRY=0

usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; }
die() { echo "[swp ] $*"; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --settings) SETTINGS=${2:?--settings needs a list}; shift 2 ;;
    --reps)     REPS=${2:?--reps needs a value};        shift 2 ;;
    --duration) DUR=${2:?--duration needs a value};     shift 2 ;;
    --hold)     HOLD=${2:?--hold needs a value};        shift 2 ;;
    --capture)  CAP=${2:?--capture needs a directory};  shift 2 ;;
    --tag)      TAG=${2:?--tag needs a name};           shift 2 ;;
    --dry-run)  DRY=1; shift ;;
    -h|--help)  usage; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
done
[ -n "$SETTINGS" ] || die "needs --settings, e.g. --settings 31,28,25 (see --help)"
[ -n "$CAP" ] || die "needs --capture"
case "$SETTINGS" in *[!0-9.,]*) die "--settings must be numbers separated by commas, got '$SETTINGS'" ;; esac
case "$REPS" in ''|0|*[!0-9]*) die "--reps must be a whole number of at least 1" ;; esac
case "$DUR" in ''|*[!0-9]*) die "--duration must be a whole number" ;; esac
[ "$DUR" -ge 400 ] || die "REFUSING --duration $DUR: time to FIXED has reached 355 s, so use 400 or more"

VALS=()
while IFS= read -r v; do VALS+=("$v"); done \
  < <(printf '%s\n' "$SETTINGS" | tr ',' '\n' | grep -v '^$' | sort -rnu)
TOTAL=$(( ${#VALS[@]} * REPS ))
[ "$TOTAL" -gt 0 ] || die "--settings is empty"

for db in "${VALS[@]}"; do
  if ! PLAN=$("$D/run_cmfix.sh" "$db" "${TAG}_x" "$CAP" --duration "$DUR" \
              --hold "$HOLD" --dry-run 2>&1); then
    echo "[swp ] run_cmfix.sh rejected these arguments:"
    printf '%s\n' "$PLAN" | sed 's/^/  /'
    exit 1
  fi
done
printf '%s\n' "$PLAN" | grep "^\[run \]"
echo "[swp ] ${VALS[*]} dB, $REPS run(s) each: $TOTAL runs, at most $(( TOTAL * (DUR + 60) / 60 )) min"
if [ "$DRY" = 1 ]; then
  for rep in $(seq 1 "$REPS"); do
    for db in "${VALS[@]}"; do echo "[dry ] $db dB, run $rep"; done
  done
  exit 0
fi
echo

mkdir -p "$OUT" || die "cannot create $OUT"
RESULTS="$OUT/$TAG.results"
: > "$RESULTS" || die "cannot write $RESULTS"

# Stop our own child by pid; run_cmfix.sh stops the two programs it started.
CHILD=""
# shellcheck disable=SC2329  # invoked by the trap
interrupted() {
  trap '' INT TERM HUP
  echo
  echo "[swp ] interrupted — stopping the current run"
  if [ -n "$CHILD" ]; then
    kill "$CHILD" 2>/dev/null
    for _ in $(seq 1 30); do
      kill -0 "$CHILD" 2>/dev/null || break
      sleep 1
    done
    kill -9 "$CHILD" 2>/dev/null
  fi
  echo "[swp ] partial results in $RESULTS"
  exit 130
}
trap interrupted INT TERM HUP

n=0
for rep in $(seq 1 "$REPS"); do
  for db in "${VALS[@]}"; do
    n=$((n + 1))
    t="${TAG}_${db}dB_r${rep}"
    L="$OUT/$t.corr.log"
    O="$OUT/$t.run.log"
    echo "=== [$(date +%H:%M:%S)] $db dB, run $rep/$REPS ($n of $TOTAL) -> $t"
    "$D/run_cmfix.sh" "$db" "$t" "$CAP" --duration "$DUR" --hold "$HOLD" \
      > "$O" 2>&1 &
    CHILD=$!
    wait "$CHILD"
    rc=$?
    CHILD=""
    # Neither case is a result for this setting. Carrying on would score every
    # later run on a dead receiver or a broken RF chain as 0%.
    if [ "$rc" = 2 ]; then
      echo "    THE RECEIVER STOPPED RESPONDING, which a level that is too strong can cause."
      echo "    Unplug and replug its USB cable before anything else. Partial results"
      echo "    are in $RESULTS"
      exit 2
    fi
    if [ "$rc" != 0 ]; then
      echo "    not a measurement (run_cmfix.sh exited $rc):"
      grep -aE "ABORTING|REFUSING|NO RF WAS|RF REPLAY FAILED|FATAL" "$O" | head -4 | sed 's/^/      /'
      echo "    full log: $O; partial results in $RESULTS"
      exit 1
    fi
    duty=$(grep -a -m1 "^FIXED after" "$L" | sed -E 's/.*: *([0-9.]+)%.*/\1/')
    ttf=$(grep -a -m1 "^time to FIXED" "$L" | sed -E 's/.*: *//')
    note=ok
    grep -qa "INCONCLUSIVE" "$L" && note=INCONCLUSIVE
    bad=$(sed -n 's/^\[run \] valid : no, //p' "$O")
    [ -n "$bad" ] && note="NOT VALID: $bad"
    echo "$db|$rep|${duty:-0.0}|${ttf:-?}|$note" >> "$RESULTS"
    echo "    FIXED after ${duty:-0.0}%   time to FIXED ${ttf:-?}$([ "$note" = ok ] || echo "   [$note]")"
  done
done

echo "=================================================================="
python3 - "$RESULTS" <<'PY'
import statistics, sys
# Runs at one setting differed by this much with nothing changed.
SCATTER = 11.0
by, excluded = {}, []
for line in open(sys.argv[1]):
    db, rep, duty, ttf, note = line.rstrip("\n").split("|")
    if note.startswith("NOT VALID: "):
        excluded.append(f"  {db} dB run {rep}: {note[11:]}")
        continue
    by.setdefault(float(db), []).append((float(duty), ttf, note))
if excluded:
    print("left out, not valid:\n" + "\n".join(excluded))
if not by:
    sys.exit("no valid run: nothing to rank")
print(f"{'dB':>6} {'FIXED after':>12} {'spread':>7} {'runs':>5}   time to FIXED")
rows = []
for db in sorted(by, reverse=True):
    d = [x[0] for x in by[db]]
    rows.append((db, statistics.mean(d), max(d) - min(d), len(d)))
    flag = "  INCONCLUSIVE" if any(x[2] != "ok" for x in by[db]) else ""
    print(f"{db:>6g} {rows[-1][1]:11.1f}% {rows[-1][2]:7.1f} {len(d):5d}   "
          + ", ".join(x[1] for x in by[db]) + flag)
print()
noise = max([SCATTER] + [r[2] for r in rows])
top = max(r[1] for r in rows)
close = [r[0] for r in rows if top - r[1] < noise]
if top <= 0.5:
    print("RESULT: no setting reached a fix. Check the chain and the corrections "
          "first.")
elif len(rows) == 1:
    print(f"RESULT: {rows[0][0]:g} dB held FIXED {top:.1f}% of the time. One "
          f"setting cannot be ranked.")
elif len(close) == 1:
    print(f"RESULT: {close[0]:g} dB, {top:.1f}%, ahead by more than the "
          f"{noise:.0f} points runs differ by.")
else:
    print("RESULT: " + ", ".join(f"{x:g}" for x in close) + " dB are within the "
          f"{noise:.0f} points runs differ by.")
    print("        Any of them will do. Prefer one with a working setting on "
          "each side of it,")
    print("        or raise --reps to separate them.")
if max(r[3] for r in rows) < 2:
    print("        One run per setting does not show the scatter: use --reps 2 "
          "or more.")
PY
rc=$?
echo
echo "[swp ] results: $RESULTS   logs: $OUT/${TAG}_*"
exit "$rc"
