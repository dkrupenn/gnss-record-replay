#!/bin/bash
# run_tests.sh — every check of the player. Needs no hardware: the radios, the
# attenuator and the receiver are simulated (simulated/).
#
# Needs numpy, pyubx2 and pyserial. pyflakes and shellcheck are used if present.
set -u

cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1
PY=${TEST_PYTHON:-python3}
logs=$(mktemp -d)
trap 'rm -rf "$logs" __pycache__ simulated/__pycache__' EXIT
names=()

start() {       # start NAME COMMAND...: run in the background, report later
  local name=$1; shift
  names+=("$name")
  ( "$@" > "$logs/$name.log" 2>&1; echo $? > "$logs/$name.rc" ) &
}

echo "python: $($PY --version 2>&1)"
start static "$PY" test_static_audit.py
if "$PY" -c "import pyflakes" 2>/dev/null; then
  start pyflakes "$PY" -m pyflakes ./*.py simulated/*.py
fi
if command -v shellcheck >/dev/null; then start shellcheck shellcheck ./*.sh; fi
start replay "$PY" test_replay.py
start nmea "$PY" test_nmea_receiver.py
start measurement "$PY" test_measurement.py
# These run in real time and mostly wait, so each gets its own process.
for t in $("$PY" -c '
import unittest, test_orchestration as t
for group in unittest.defaultTestLoader.loadTestsFromModule(t):
    for case in group: print(case.id().split(".", 1)[1])'); do
  start "$t" "$PY" test_orchestration.py "$t"
done
wait

fail=0
for n in "${names[@]}"; do
  if [ "$(cat "$logs/$n.rc")" = 0 ]; then
    printf '%-76s PASS\n' "$n"
  else
    printf '%-76s FAIL\n' "$n"
    fail=$((fail + 1))
    tail -40 "$logs/$n.log" | sed 's/^/    | /'
  fi
done
if [ "$fail" = 0 ]; then echo "ALL PASS: ${#names[@]} checks"; exit 0; fi
echo "$fail of ${#names[@]} FAILED"
exit 1
