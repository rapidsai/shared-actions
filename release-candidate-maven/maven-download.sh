#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
#
# Stands in for rapids-download-from-github in a Maven release row. A project's CI script may download a Maven
# build of an earlier job by its GitHub artifact name and expect pom.xml and the unclassified JAR in the returned
# directory (cuvs ci/build_lucene.sh: "cuvs-java-cuda${RAPIDS_CUDA_VERSION}"). In a release row dependency setup has
# already unpacked that upstream unit's verified catalog archive into MAVEN_LOCAL_REPO, so a name the release file
# declares is served from there. Every other name goes to the downloader this shim was installed in front of.
#
# Installed by install_download_shim.py, which writes the declarations below this header.
set -euo pipefail

serve_from_local_repository() {
  local coordinate="$1"
  local group="${coordinate%%:*}" artifact="${coordinate#*:}"
  local repository="${MAVEN_LOCAL_REPO:?dependency setup sets MAVEN_LOCAL_REPO for a Maven release row}"
  local directory="${repository}/${group//.//}/${artifact}"
  local -a versions=()
  if [[ -d "${directory}" ]]; then
    mapfile -t versions < <(find "${directory}" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort)
  fi
  if [[ "${#versions[@]}" -ne 1 ]]; then
    echo "${coordinate} must have exactly one version in ${repository}, found ${#versions[@]}" >&2
    exit 1
  fi
  local stem="${directory}/${versions[0]}/${artifact}-${versions[0]}"
  if [[ ! -f "${stem}.jar" || ! -f "${stem}.pom" ]]; then
    echo "${coordinate}:${versions[0]} in ${repository} has no JAR and POM" >&2
    exit 1
  fi
  local output
  output="$(mktemp -d "${RUNNER_TEMP:-/tmp}/maven-download.XXXXXX")"
  cp -- "${stem}.jar" "${output}/"
  cp -- "${stem}.pom" "${output}/pom.xml"
  printf '%s\n' "${output}"
}

# shellcheck disable=SC2034 # read by the declarations appended below
name="${1:?usage: rapids-download-from-github <artifact-name> [destination]}"
