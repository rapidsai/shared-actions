#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

set -euo pipefail

if [[ $# -ne 1 || -z "$1" ]]; then
  echo "usage: index-conda-channel.sh CHANNEL_DIRECTORY" >&2
  exit 2
fi

# One worker: conda-index starts one process per CPU (up to 48) by default, and they share one SQLite cache whose
# writers give up after a 5-second lock wait ("database is locked"). It reads only each package's metadata member, so
# a single worker is still quick.
if command -v conda >/dev/null; then
  conda index --threads 1 "$1"
elif python3 -c 'import conda_index' >/dev/null 2>&1; then
  python3 -m conda_index --threads 1 "$1"
else
  echo "conda or the conda-index Python module is required to index the private candidate channel" >&2
  exit 1
fi
