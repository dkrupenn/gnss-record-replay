#!/bin/bash
# run_tests.sh — every check in this project, in order of how fast it fails.
#
# Nothing here needs a radio: the UHD-dependent modules are loaded with stubs.
#
# Layers, cheapest first:
#   1. syntax      py_compile + bash -n over everything
#   2. lint        pyflakes (undefined names, unbound locals)
#   3. static      cross-file audits for the bug classes that have shipped here
#   4. behaviour   the recorder against simulated radios, the NTRIP client
#                  against a fake caster, DSP against ground truth
set -u

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$D"
PY=${TEST_PYTHON:-python3}

pass=0; fail=0; skipped=0; failed=()

step() {
  local name="$1"; shift
  printf '%-38s ' "$name"
  local out
  if out=$("$@" 2>&1); then
    echo "PASS"
    pass=$((pass + 1))
  else
    echo "FAIL"
    fail=$((fail + 1))
    failed+=("$name")
    printf '%s\n' "$out" | tail -25 | sed 's/^/    | /'
  fi
}

echo "python: $($PY --version 2>&1)   dir: $D"
echo

echo "--- 1. syntax ---------------------------------------------------------"
step "python compiles" $PY - <<'EOF'
import glob, sys
bad = []
for f in sorted(glob.glob("*.py")):
    try:
        compile(open(f, encoding="utf-8").read(), f, "exec")
    except SyntaxError as e:
        bad.append(f"{f}: {e}")
if bad:
    print("\n".join(bad)); sys.exit(1)
print(f"{len(glob.glob('*.py'))} files")
EOF

step "shell parses" bash -c '
for f in *.sh; do bash -n "$f" || exit 1; done; echo "$(ls *.sh | wc -l) files"'

echo
echo "--- 2. lint -----------------------------------------------------------"
# Only real findings fail the build: f-string-without-placeholder and
# unused-import are style, not correctness.
if ! $PY -c "import pyflakes" 2>/dev/null; then
  echo "pyflakes                               SKIPPED (pip install pyflakes)"
  skipped=$((skipped + 1))
else
step "pyflakes" bash -c "
out=\$($PY -m pyflakes *.py 2>&1 | grep -vE 'f-string is missing|imported but unused')
if [ -n \"\$out\" ]; then printf '%s\n' \"\$out\"; exit 1; fi
echo clean"
fi

echo
echo "--- 3. static audits --------------------------------------------------"
step "test_static_audit.py" $PY test_static_audit.py

echo
echo "--- 4. recorder, corrections, signal path -----------------------------"
# Independent of each other, so run side by side and report in order.
logs=$(mktemp -d)
tests="test_recorder test_corrections test_tools test_pool_pipeline
       test_gapfill test_iq_check test_cut_capture"
for t in $tests; do
  ( $PY "$t.py" > "$logs/$t.log" 2>&1; echo $? > "$logs/$t.rc" ) &
done
wait
for t in $tests; do
  step "$t.py" bash -c 'cat "$1.log"; exit "$(cat "$1.rc")"' _ "$logs/$t"
done
rm -rf "$logs"

echo
echo "======================================================================"
if [ "$fail" -eq 0 ]; then
  echo "ALL PASS — $pass checks$([ "$skipped" -gt 0 ] && echo ", $skipped skipped")"
else
  echo "$fail FAILED, $pass passed$([ "$skipped" -gt 0 ] && echo ", $skipped skipped")"
  for f in "${failed[@]}"; do echo "  - $f"; done
fi
rm -rf __pycache__
exit $((fail > 0))
