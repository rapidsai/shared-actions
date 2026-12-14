#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
#
# Print the Conda channels a verified release train's external components come from, space separated (empty when
# there are none). External components release on their own schedule; the train pins their exact published
# releases in its locks, so a candidate build may read them from this channel after conda-forge. Only reviewed
# channels are accepted, never a nightly one.
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "usage: external-conda-channels.sh RELEASE_TRAIN_JSON" >&2
  exit 2
fi

jq -er '
  (.external_components // {}) as $components
  | if ($components | type) != "object" then error("release train external_components must be an object") else . end
  | [$components[] | select((.conda_packages // []) | length > 0) | .conda_channel] | unique
  | (map(select(. != "rapidsai"))) as $unreviewed
  | if ($unreviewed | length) > 0
    then error("release train names an unreviewed external component Conda channel: \($unreviewed | join(", "))")
    else join(" ")
    end
' "$1"
