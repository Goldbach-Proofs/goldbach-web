#!/bin/sh
set -eu
export PUBLIC_ORIGIN=https://www.goldbach.tech
cd "$(dirname "$0")/.."
python3 -m compileall -q deploy tools ops benchmarks tests
python3 tools/build_assets.py --check
for script in deploy/*.js deploy/src/js/*.mjs; do node --check "$script"; done
node --test tests/frontend/*.test.cjs tests/frontend/*.test.mjs
python3 -m unittest discover -s tests -t . -p 'test_*.py'
