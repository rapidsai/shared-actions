#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

set -euo pipefail

repository_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
environment="$(mktemp -d)"
trap 'rm -rf "${environment}"' EXIT

python3 -m venv "${environment}"
"${environment}/bin/python" -m pip install --quiet --no-deps --require-hashes \
  -r "${repository_root}/ci/package-escrow-proxy-tests.txt"
"${environment}/bin/python" -m pytest -p no:cacheprovider "${repository_root}/tests/test_package_escrow_proxy.py"
