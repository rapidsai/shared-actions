#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
#
# Run pip for gha-tools' rapids-pip-retry (RAPIDS_PIP_EXE) in a candidate build.
#
# Setup exports PIP_BUILD_CONSTRAINT so an isolated build takes its tools from the train's lock. pip refuses that
# setting for a build without isolation ("--build-constraint cannot be used with --no-build-isolation"), and many C++
# wheels build that way with tools they installed under PIP_CONSTRAINT. So drop it for those calls only.

set -euo pipefail

isolated=true
# pip reads this variable as the value of build isolation itself, so 0 means "no isolation" (pypa/pip#5735).
case "${PIP_NO_BUILD_ISOLATION:-}" in
  0|[Nn]|[Nn][Oo]|[Ff]|[Ff][Aa][Ll][Ss][Ee]|[Oo][Ff][Ff])
    isolated=false
    ;;
esac
for argument in "$@"; do
  if [[ "${argument}" == "--no-build-isolation" ]]; then
    isolated=false
  fi
done
if [[ "${isolated}" == "false" ]]; then
  unset PIP_BUILD_CONSTRAINT
fi

exec python -m pip "$@"
