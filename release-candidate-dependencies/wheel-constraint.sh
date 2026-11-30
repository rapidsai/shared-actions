#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
#
# Download the train's wheel lock for this row as its pip and uv constraints, and print the file's path. Prints
# nothing for a row that resolves no Python packages.
#
# Wheel rows always need it. Maven rows that carry a Python version build in the ci-wheel image and may install Python
# tools there: cudf's Maven build installs cmake and ninja with uv, and gha-tools' rapids-init-uv refuses a candidate
# build without the train's constraints (release run 46461538619). A Maven row without a Python version gets none, so
# any uv use there still fails in rapids-init-uv rather than resolving unconstrained.
#
# Usage: wheel-constraint.sh FAMILY PYTHON_VERSION LOCKS_RECEIPT PLATFORM CUDA_MAJOR TRAIN_ROOT DESTINATION

set -euo pipefail

if [[ $# -ne 7 ]]; then
  echo "usage: wheel-constraint.sh FAMILY PYTHON_VERSION LOCKS_RECEIPT PLATFORM CUDA_MAJOR TRAIN_ROOT DESTINATION" >&2
  exit 2
fi
family="$1"
python_version="$2"
locks="$3"
platform="$4"
cuda_major="$5"
root="$6"
destination="$7"
script_directory="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "${family}" in
  wheel)
    if [[ -z "${python_version}" ]]; then
      echo "wheel rows need a Python version to select the train's wheel lock" >&2
      exit 1
    fi
    ;;
  maven)
    if [[ -z "${python_version}" ]]; then
      exit 0
    fi
    ;;
  *)
    exit 0
    ;;
esac

record="$(python3 "${script_directory}/select_lock.py" \
  --locks "${locks}" \
  --platform "${platform}" \
  --cuda-major "${cuda_major}" \
  --python-version "${python_version}")"
lock_path="$(jq -r '.path' <<<"${record}")"
lock_sha256="$(jq -r '.sha256' <<<"${record}")"
# stdout carries only the constraint path; the download log goes to stderr.
aws s3 cp --no-progress "${root}/inputs/${lock_path}" "${destination}" >&2
if [[ "$(sha256sum "${destination}" | awk '{print $1}')" != "${lock_sha256}" ]]; then
  rm -f "${destination}"
  echo "stored wheel lock does not match the release train" >&2
  exit 1
fi
printf '%s\n' "${destination}"
