#!/usr/bin/env bash
# Run the portable capture station's automated verification suite.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

echo "==> Python compile check"
python3 -m compileall -q capture_station tests scripts

echo "==> Unit/integration tests"
python3 -m unittest discover -s tests -v

echo "==> Deterministic fault matrix"
python3 -m capture_station.cli fault-matrix --output docs/fault-matrix-report.json

echo "==> Two-process disjoint-repair concurrency"
rm -rf runtime/concurrency-check
python3 scripts/concurrency_check.py \
  --root runtime/concurrency-check \
  --rounds 1 --photos-per-page 20 --size 32

echo "==> Real subprocess crash/restart at rename-ack boundary"
rm -rf runtime/process-fault-check
python3 scripts/process_fault_check.py --root runtime/process-fault-check

echo
echo "All standard checks passed."
echo "Optional 100,000-file real-disk fast-path proof:"
echo "  python3 scripts/fast_path_check.py --root runtime/fast-path-100k --decoy-count 100000"
