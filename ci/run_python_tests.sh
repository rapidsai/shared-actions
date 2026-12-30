#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

# Run every Python test of the actions. The escrow proxy's tests have a job of their own.
set -euo pipefail

repository_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
environment="$(mktemp -d)"
trap 'rm -rf "${environment}"' EXIT

shopt -s nullglob
tests=()
for test in "${repository_root}"/tests/test_*.py; do
  [[ "${test}" == */test_package_escrow_* ]] || tests+=("${test}")
done
if [[ ${#tests[@]} -eq 0 ]]; then
  echo "::error::There are no Python tests in tests/ to run." >&2
  exit 1
fi

python3 -m venv "${environment}"
"${environment}/bin/python" -m pip install --quiet --no-deps --require-hashes \
  -r "${repository_root}/ci/python-tests.txt"
"${environment}/bin/python" -m pytest -p no:cacheprovider --numprocesses auto "${tests[@]}"
