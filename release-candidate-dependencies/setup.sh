#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

# Candidate dependencies remain train-scoped and private.  We first retrieve
# the small release train and catalog envelopes, then download only files for
# the current unit's declared *build* prerequisites.  In particular, this must
# never turn all completed candidate outputs into a shared package channel.
set -euo pipefail

script_directory="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# The helper is adjacent to this script but its absolute action path is dynamic.
# shellcheck disable=SC1091
source "${script_directory}/platform.sh"

require_value() {
  local name="$1"
  local value="$2"
  if [[ -z "${value}" || "${value}" == *$'\n'* || "${value}" == *$'\r'* ]]; then
    echo "${name} must be a non-empty single-line string" >&2
    exit 1
  fi
}

for value in GITHUB_ENV GITHUB_PATH RUNNER_TEMP GITHUB_REPOSITORY RELEASE_CANDIDATE_BUCKET RELEASE_CANDIDATE_TRAIN_PREFIX RELEASE_CANDIDATE_TRAIN_SHA256 RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL RELEASE_CANDIDATE_ARTIFACT_FAMILY; do
  require_value "${value}" "${!value:-}"
done
# Train-inputs-only setup is for a job that publishes from the train but builds and installs nothing, such as
# docker's multiarch manifest job: it verifies the train and exports the implementation revisions and the source and
# build input records the catalog upload needs, then stops before staging any package (release run 50096370162 ran
# that job without setup, and its upload had none of them). It has no matrix row, so every row input is refused.
train_inputs_only="${RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY:-false}"
if [[ "${train_inputs_only}" != "true" && "${train_inputs_only}" != "false" ]]; then
  echo "RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY must be true or false" >&2
  exit 1
fi
if [[ "${train_inputs_only}" == "true" ]]; then
  for row_input in \
    arch:RELEASE_CANDIDATE_ARCH cuda-version:RELEASE_CANDIDATE_CUDA_VERSION \
    python-version:RELEASE_CANDIDATE_PYTHON_VERSION row-entrypoint:RELEASE_CANDIDATE_ROW_ENTRYPOINT \
    row-identity:RELEASE_CANDIDATE_ROW_IDENTITY row-matrix:RELEASE_CANDIDATE_ROW_MATRIX \
    image-row:RELEASE_CANDIDATE_IMAGE_ROW image-preflight-file:RELEASE_CANDIDATE_IMAGE_PREFLIGHT_FILE \
    consumer-id:RELEASE_CANDIDATE_CONSUMER_ID runtime-image-reference:RELEASE_CANDIDATE_RUNTIME_IMAGE_REFERENCE; do
    variable="${row_input#*:}"
    if [[ -n "${!variable:-}" ]]; then
      echo "train-inputs-only setup takes no ${row_input%%:*}" >&2
      exit 1
    fi
  done
  if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" != "false" ]]; then
    echo "train-inputs-only setup prepares no Conda channel" >&2
    exit 1
  fi
else
  for value in RELEASE_CANDIDATE_ARCH RELEASE_CANDIDATE_CUDA_VERSION; do
    require_value "${value}" "${!value:-}"
  done
fi
if [[ ! "${RELEASE_CANDIDATE_TRAIN_SHA256}" =~ ^[[:xdigit:]]{64}$ ]]; then
  echo "RELEASE_CANDIDATE_TRAIN_SHA256 must be a SHA-256 digest" >&2
  exit 1
fi
if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" != "true" && "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" != "false" ]]; then
  echo "RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL must be true or false" >&2
  exit 1
fi
if [[ "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "conda" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "wheel" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "maven" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "docs" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "container" ]]; then
  echo "RELEASE_CANDIDATE_ARTIFACT_FAMILY must be conda, wheel, maven, docs, or container" >&2
  exit 1
fi
if [[ "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" == "wheel" && -z "${RELEASE_CANDIDATE_PYTHON_VERSION:-}" ]]; then
  echo "RELEASE_CANDIDATE_PYTHON_VERSION is required for wheel candidate dependencies" >&2
  exit 1
fi
# The producer is the repository being built. It is the run repository unless a train-generated run names it.
producer_repository="${RELEASE_CANDIDATE_PRODUCER_REPOSITORY:-${GITHUB_REPOSITORY}}"
if [[ ! "${producer_repository}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
  echo "producer repository must use owner/repository format" >&2
  exit 1
fi
# A named producer must also name the producer commit being built; the run's
# own GITHUB_SHA is the release-tracking commit in a train-generated run.
producer_sha="${RELEASE_CANDIDATE_PRODUCER_SHA:-}"
if [[ -n "${RELEASE_CANDIDATE_PRODUCER_REPOSITORY:-}" && -z "${producer_sha}" ]]; then
  echo "candidate producer SHA is required when a producer repository is named" >&2
  exit 1
fi
if [[ -z "${RELEASE_CANDIDATE_PRODUCER_REPOSITORY:-}" && -n "${producer_sha}" ]]; then
  echo "candidate producer SHA requires a producer repository" >&2
  exit 1
fi
producer_sha="${producer_sha:-${GITHUB_SHA:-}}"
require_value "candidate producer SHA" "${producer_sha}"
if [[ ! "${producer_sha}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "candidate producer SHA must be a full 40-character commit" >&2
  exit 1
fi
candidate_unit_id="${RELEASE_CANDIDATE_UNIT_ID:-${RELEASE_CANDIDATE_ARTIFACT_FAMILY}:${producer_repository##*/}}"
implementation_mode="${RELEASE_CANDIDATE_IMPLEMENTATION_MODE:-reusable}"
if [[ "${implementation_mode}" != "reusable" && "${implementation_mode}" != "direct" ]]; then
  echo "release-candidate implementation mode must be reusable or direct" >&2
  exit 1
fi
if [[ ! "${candidate_unit_id}" =~ ^${RELEASE_CANDIDATE_ARTIFACT_FAMILY}:[A-Za-z0-9_.-]+$ ]]; then
  echo "RELEASE_CANDIDATE_UNIT_ID must use the selected family and a safe train unit name" >&2
  exit 1
fi
image_preflight_file="${RELEASE_CANDIDATE_IMAGE_PREFLIGHT_FILE:-}"
image_preflight_consumer="${RELEASE_CANDIDATE_CONSUMER_ID:-}"
runtime_image_reference="${RELEASE_CANDIDATE_RUNTIME_IMAGE_REFERENCE:-}"
if [[ -n "${image_preflight_file}" || -n "${image_preflight_consumer}" || -n "${runtime_image_reference}" ]]; then
  if [[ -z "${image_preflight_file}" || -z "${image_preflight_consumer}" || -z "${runtime_image_reference}" ]]; then
    echo "image preflight file, consumer ID, and digest-pinned runtime image reference must be supplied together" >&2
    exit 1
  fi
  require_value "producer SHA" "${producer_sha}"
  if [[ ! "${producer_sha}" =~ ^[[:xdigit:]]{40}$ ]]; then
    echo "producer SHA must be a full source revision when image preflight is enabled" >&2
    exit 1
  fi
  if [[ ! "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" =~ ^(conda|wheel|maven|docs)$ ]]; then
    echo "image preflight is supported only for downstream package and docs units" >&2
    exit 1
  fi
  if [[ -z "${RELEASE_CANDIDATE_PYTHON_VERSION:-}" ]]; then
    echo "RELEASE_CANDIDATE_PYTHON_VERSION is required when image preflight is enabled" >&2
    exit 1
  fi
fi

# The train's locked shared-workflows, shared-actions and gha-tools revisions and repositories.
read_build_implementation_revisions() {
  build_implementation_revisions="$(jq -ceS '
    .build_implementation_revisions as $revisions
    | if ($revisions | type) != "object" then error("build implementation revisions must be an object")
      elif (["gha-tools", "shared-actions", "shared-workflows"] | all(.[]; . as $name | $revisions | has($name))) | not
        then error("missing required build implementation revision")
      elif ($revisions | all(to_entries[]; (.key | type) == "string" and (.value | type) == "string" and (.value | test("^[0-9a-f]{40}$"))))
        then $revisions
      else error("invalid build implementation revision")
      end
  ' "${workspace}/release-train.json")" || {
    echo "release train must lock shared-workflows, shared-actions, and gha-tools; regenerate the train" >&2
    exit 1
  }
  build_implementation_repositories="$(jq -ceS '
    (.build_implementation_repositories // {
      "gha-tools": "rapidsai/gha-tools",
      "shared-actions": "rapidsai/shared-actions",
      "shared-workflows": "rapidsai/shared-workflows"
    }) as $repositories
    | if ($repositories | type) != "object" then error("build implementation repositories must be an object")
      elif (["gha-tools", "shared-actions", "shared-workflows"] | sort) != ($repositories | keys | sort)
        then error("build implementation repositories must name exactly the supported tools")
      elif ($repositories | all(to_entries[];
        (.key | type) == "string"
        and (.value | type) == "string"
        and (.value | test("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"))))
        and ($repositories["gha-tools"] | endswith("/gha-tools"))
        and ($repositories["shared-actions"] | endswith("/shared-actions"))
        and ($repositories["shared-workflows"] | endswith("/shared-workflows"))
        then $repositories
      else error("invalid build implementation repository")
      end
  ' "${workspace}/release-train.json")" || {
    echo "release train has invalid build_implementation_repositories" >&2
    exit 1
  }
}

require_expected_revision() {
  local label="$1"
  local expected_repository="$2"
  local expected_revision="$3"
  local actual_repository="$4"
  local actual_revision="$5"
  local usage_repository="$6"
  if [[ "${actual_repository}" != "${expected_repository}" || "${actual_revision}" != "${expected_revision}" ]]; then
    echo "${label} usage in ${usage_repository} does not match the frozen release train: train expects ${expected_repository}@${expected_revision:0:8}, got ${actual_repository}@${actual_revision:0:8}" >&2
    exit 1
  fi
}

root="s3://${RELEASE_CANDIDATE_BUCKET}/${RELEASE_CANDIDATE_TRAIN_PREFIX}/${RELEASE_CANDIDATE_TRAIN_SHA256}"
repository="${producer_repository#*/}"
if [[ "${train_inputs_only}" != "true" ]]; then
  cuda_major="${RELEASE_CANDIDATE_CUDA_VERSION%%.*}"
  conda_platform="$(conda_platform_for_arch "${RELEASE_CANDIDATE_ARCH}")"
  wheel_platform="$(wheel_platform_for_arch "${RELEASE_CANDIDATE_ARCH}")"
fi
workspace="${RUNNER_TEMP}/release-candidate-dependencies"
channel="${workspace}/conda-channel"
wheelhouse="${workspace}/wheelhouse"
# PIP_FIND_LINKS separates locations with whitespace and UV_FIND_LINKS with commas.
if [[ "${wheelhouse}" =~ [,[:space:]] ]]; then
  echo "candidate wheelhouse path must not contain a comma or whitespace: ${wheelhouse}" >&2
  exit 1
fi
tools="${workspace}/tools"
manifests="${workspace}/catalog-manifests"
mkdir -p "${wheelhouse}" "${tools}" "${manifests}"
if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" == "true" ]]; then
  mkdir -p "${channel}"/{linux-64,linux-aarch64,noarch}
fi

# The train is the authorization boundary.  A missing record means the
# coordinator did not stage this candidate correctly; guessing from S3 paths
# would make unrelated outputs available to the job.
aws s3 cp --no-progress "${root}/release-train.json" "${workspace}/release-train.json"
actual_train_sha256="$(jq -cSj 'del(.train_sha256)' "${workspace}/release-train.json" | sha256sum | awk '{print $1}')"
if [[ "${actual_train_sha256}" != "${RELEASE_CANDIDATE_TRAIN_SHA256}" ]]; then
  echo "stored release train does not match RELEASE_CANDIDATE_TRAIN_SHA256" >&2
  exit 1
fi
if [[ "${train_inputs_only}" == "true" ]]; then
  read_build_implementation_revisions
  require_expected_revision \
    "shared-actions" \
    "$(jq -r '."shared-actions"' <<<"${build_implementation_repositories}")" \
    "$(jq -r '."shared-actions"' <<<"${build_implementation_revisions}")" \
    "${RELEASE_CANDIDATE_SHARED_ACTIONS_REPOSITORY:-}" \
    "${RELEASE_CANDIDATE_SHARED_ACTIONS_REVISION:-}" \
    "${RELEASE_CANDIDATE_SHARED_WORKFLOWS_REPOSITORY:-${GITHUB_REPOSITORY}}"
  candidate_source_inputs="${workspace}/candidate-source-inputs.json"
  candidate_build_inputs="${workspace}/candidate-build-inputs.json"
  bash "${script_directory}/write-source-inputs.sh" \
    --train "${workspace}/release-train.json" \
    --output "${candidate_source_inputs}" \
    --target-unit "${candidate_unit_id}"
  python3 "${script_directory}/row_key_inputs.py" build-inputs \
    --train "${workspace}/release-train.json" \
    --source-inputs "${candidate_source_inputs}" >"${candidate_build_inputs}"
  # The job installs no gha-tools; the upload checks this against the train, which is where it comes from.
  {
    printf 'RELEASE_CANDIDATE_BUCKET=%s\n' "${RELEASE_CANDIDATE_BUCKET}"
    printf 'RELEASE_CANDIDATE_TRAIN_PREFIX=%s\n' "${RELEASE_CANDIDATE_TRAIN_PREFIX}"
    printf 'RELEASE_CANDIDATE_TRAIN_SHA256=%s\n' "${RELEASE_CANDIDATE_TRAIN_SHA256}"
    printf 'RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REVISIONS=%s\n' "${build_implementation_revisions}"
    printf 'RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REPOSITORIES=%s\n' "${build_implementation_repositories}"
    printf 'RELEASE_CANDIDATE_GHA_TOOLS_REVISION=%s\n' "$(jq -r '."gha-tools"' <<<"${build_implementation_revisions}")"
    printf 'RELEASE_CANDIDATE_BUILD_INPUTS=%s\n' "${candidate_build_inputs}"
    printf 'RELEASE_CANDIDATE_SOURCE_INPUTS=%s\n' "${candidate_source_inputs}"
    printf 'RAPIDS_RELEASE_CANDIDATE_TRAIN_FILE=%s\n' "${workspace}/release-train.json"
    printf 'RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY=true\n'
  } >>"${GITHUB_ENV}"
  exit 0
fi
dependency_summary="$(jq -cer --arg target "${candidate_unit_id}" '
  (.release_units | map({key: .id, value: .}) | from_entries) as $units
  | def closure($id):
      ($units[$id].dependencies // []) as $dependencies
      | if ($dependencies | type) != "array" then
          error("release unit dependencies must be an array")
        elif any($dependencies[]; type != "string" or $units[.] == null) then
          error("release unit references an unknown dependency")
        else
          $dependencies
          | map(select($units[.] != null and $units[.].artifact_family != "source") | ., closure(.))
          | flatten | unique
        end;
  if ($units[$target] == null or $units[$target].artifact_family == "source") then
    error("release train has no candidate build unit")
  else
    closure($target) as $dependencies
    | {dependency_count: ($dependencies | length),
       conda_dependency_count: ([$dependencies[] | select(startswith("conda:"))] | length)}
  end
' "${workspace}/release-train.json")" || {
  echo "unable to verify candidate dependencies from the release train" >&2
  exit 1
}
conda_dependency_count="$(jq -r '.conda_dependency_count' <<<"${dependency_summary}")"
if [[ "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" == "container" \
  && "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" != "true" ]]; then
  if [[ "${conda_dependency_count}" != "0" ]]; then
    echo "train declares a Conda dependency but prepare-conda-channel is false" >&2
    exit 1
  fi
fi
external_conda_channels="$(bash "${script_directory}/external-conda-channels.sh" "${workspace}/release-train.json")" || {
  echo "unable to read the release train's external component Conda channels" >&2
  exit 1
}
rapids_cmake_sha="$(jq -r '.build_tool_revisions["rapids-cmake"] // empty' "${workspace}/release-train.json")"
if [[ ! "${rapids_cmake_sha}" =~ ^[[:xdigit:]]{40}$ ]]; then
  echo "release train must lock rapids-cmake with build_tool_revisions.rapids-cmake; regenerate the train" >&2
  exit 1
fi
# Every CMake configure of this row takes rapids-cmake from this tree instead of downloading it (GitHub's archive
# answered 504 in 26.12 release runs 45922055714 and 45926793154). A release-file row (it names its entrypoint) must
# use the tree Create/Update Train staged beside the train; other rows fall back to a retried download.
rapids_cmake_source="${workspace}/rapids-cmake-source"
require_staged_rapids_cmake=false
if [[ -n "${RELEASE_CANDIDATE_ROW_ENTRYPOINT:-}" ]]; then
  require_staged_rapids_cmake=true
fi
bash "${script_directory}/prepare-rapids-cmake.sh" "${rapids_cmake_sha}" "${rapids_cmake_source}" \
  "${require_staged_rapids_cmake}"
read_build_implementation_revisions
gha_tools_revision="$(jq -r '."gha-tools"' <<<"${build_implementation_revisions}")"
shared_actions_revision="$(jq -r '."shared-actions"' <<<"${build_implementation_revisions}")"
shared_workflows_revision="$(jq -r '."shared-workflows"' <<<"${build_implementation_revisions}")"
candidate_sccache="$(jq -r '
  if ((.candidate_build_policy | type) == "object")
     and ((.candidate_build_policy.sccache | type) == "boolean")
  then .candidate_build_policy.sccache
  else empty
  end
' "${workspace}/release-train.json")"
if [[ "${candidate_sccache}" != "true" && "${candidate_sccache}" != "false" ]]; then
  echo "release train must declare candidate_build_policy.sccache as true or false; regenerate the train" >&2
  exit 1
fi
candidate_release_version="$(jq -er '.release_version | select(type == "string" and test("^[0-9]{2}\\.[0-9]{2}$"))' "${workspace}/release-train.json")" || {
  echo "release train has no valid release_version" >&2
  exit 1
}
candidate_unit_version="$(bash "${script_directory}/select-unit-version.sh" \
  "${workspace}/release-train.json" "${candidate_unit_id}")" || {
  echo "release train has no valid version contract for ${candidate_unit_id}" >&2
  exit 1
}
source_manifest="${workspace}/source-manifest.json"
python3 "${script_directory}/write_source_manifest.py" \
  --train "${workspace}/release-train.json" --output "${source_manifest}"


require_expected_revision \
  "shared-actions" \
  "$(jq -r '."shared-actions"' <<<"${build_implementation_repositories}")" \
  "${shared_actions_revision}" \
  "${RELEASE_CANDIDATE_SHARED_ACTIONS_REPOSITORY:-}" \
  "${RELEASE_CANDIDATE_SHARED_ACTIONS_REVISION:-}" \
  "${RELEASE_CANDIDATE_SHARED_WORKFLOWS_REPOSITORY:-${GITHUB_REPOSITORY}}"
if [[ "${implementation_mode}" == "reusable" ]]; then
  require_expected_revision \
    "shared-workflows" \
    "$(jq -r '."shared-workflows"' <<<"${build_implementation_repositories}")" \
    "${shared_workflows_revision}" \
    "${RELEASE_CANDIDATE_SHARED_WORKFLOWS_REPOSITORY:-}" \
    "${RELEASE_CANDIDATE_SHARED_WORKFLOWS_REVISION:-}" \
    "${GITHUB_REPOSITORY}"
fi

if ! command -v git >/dev/null; then
  echo "git is required to install the train-locked gha-tools revision" >&2
  exit 1
fi
gha_tools_directory="${workspace}/gha-tools"
git init --quiet "${gha_tools_directory}"
gha_tools_repository="$(jq -r '."gha-tools"' <<<"${build_implementation_repositories}")"
git -C "${gha_tools_directory}" remote add origin "https://github.com/${gha_tools_repository}.git"
git -C "${gha_tools_directory}" fetch --quiet --depth 1 origin "${gha_tools_revision}"
git -C "${gha_tools_directory}" checkout --quiet --detach FETCH_HEAD
actual_gha_tools_revision="$(git -C "${gha_tools_directory}" rev-parse HEAD)"
if [[ "${actual_gha_tools_revision}" != "${gha_tools_revision}" ]]; then
  echo "gha-tools checkout does not match the frozen release train: expected ${gha_tools_revision}, got ${actual_gha_tools_revision}" >&2
  exit 1
fi
PATH="${gha_tools_directory}/tools:${PATH}"
# Wheel builds may expose a normalized package version that RAPIDS CMake cannot
# parse. Use the frozen Conda source version for the CMake generator, while
# leaving wheel package metadata independent.
if [[ "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" == "wheel" ]]; then
  RAPIDS_RELEASE_CANDIDATE_CMAKE_VERSION="$(bash "${script_directory}/select-cmake-source-version.sh" "${workspace}/release-train.json" "${candidate_unit_id}")"
  export RAPIDS_RELEASE_CANDIDATE_CMAKE_VERSION
fi
bash "${script_directory}/install-version-override.sh" "${tools}"
# scikit-build-core may use the CMake wheel rather than resolving `cmake` from
# PATH, so its configure call can bypass the candidate CMake wrapper below.
# Its supported environment configuration is additive and reaches both the
# bundled and system CMake implementations.  Put the immutable train value
# last so it wins over an inherited generic definition of the same cache key.
skbuild_cmake_define="rapids-cmake-sha=${rapids_cmake_sha};FETCHCONTENT_SOURCE_DIR_RAPIDS-CMAKE=${rapids_cmake_source}"
if [[ -n "${SKBUILD_CMAKE_DEFINE:-}" ]]; then
  require_value "SKBUILD_CMAKE_DEFINE" "${SKBUILD_CMAKE_DEFINE}"
  skbuild_cmake_define="${SKBUILD_CMAKE_DEFINE};${skbuild_cmake_define}"
fi

# Schema-2 trains keep generated input evidence in compact, checksum-addressed
# receipts. Download those before resolving this job's lock packages. Older
# trains retain the inline fields during the migration period.
if ! jq -e '.input_receipts | type == "object"' "${workspace}/release-train.json" >/dev/null; then
  echo "release train must contain checksum-addressed input receipts; regenerate the train" >&2
  exit 1
fi
for receipt_name in locks variants; do
  receipt_path="$(jq -r --arg name "${receipt_name}" '.input_receipts[$name].path // empty' "${workspace}/release-train.json")"
  receipt_sha256="$(jq -r --arg name "${receipt_name}" '.input_receipts[$name].sha256 // empty' "${workspace}/release-train.json")"
  if [[ -z "${receipt_path}" || "${receipt_path}" == /* || "${receipt_path}" == *".."* || ! "${receipt_sha256}" =~ ^[[:xdigit:]]{64}$ ]]; then
    echo "release train contains an unsafe ${receipt_name} receipt reference" >&2
    exit 1
  fi
  receipt_file="${workspace}/${receipt_name}-receipt.json"
  aws s3 cp --no-progress "${root}/inputs/${receipt_path}" "${receipt_file}"
  if [[ "$(sha256sum "${receipt_file}" | awk '{print $1}')" != "${receipt_sha256}" ]]; then
    echo "stored ${receipt_name} receipt does not match the release train" >&2
    exit 1
  fi
done
lock_source="${workspace}/locks-receipt.json"
variant_source="${workspace}/variants-receipt.json"
candidate_build_inputs="${workspace}/candidate-build-inputs.json"

if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" == "true" ]]; then
  mapfile -t bootstrap_records < <(jq -cer '.bootstrap_conda[]?' "${lock_source}")
  bootstrap_packages="$(printf '%s\n' "${bootstrap_records[@]}" | jq -Rsc 'split("\n") | map(select(length > 0) | fromjson | .package) | sort')"
  if [[ "${bootstrap_packages}" != '["rapids-build-backend","rapids-dependency-file-generator"]' ]]; then
    echo "release train must contain the complete Conda bootstrap tool bundle" >&2
    exit 1
  fi
  for record in "${bootstrap_records[@]}"; do
    bootstrap_path="$(jq -r '.path // empty' <<<"${record}")"
    bootstrap_sha256="$(jq -r '.sha256 // empty' <<<"${record}")"
    bootstrap_filename="${bootstrap_path##*/}"
    if [[ "${bootstrap_path}" != bootstrap-channel/noarch/* \
      || "${bootstrap_filename}" == *".."* \
      || ! "${bootstrap_filename}" =~ \.(conda|tar\.bz2)$ \
      || ! "${bootstrap_sha256}" =~ ^[[:xdigit:]]{64}$ ]]; then
      echo "release train contains an unsafe Conda bootstrap package reference" >&2
      exit 1
    fi
    bootstrap_destination="${channel}/noarch/${bootstrap_filename}"
    aws s3 cp --no-progress "${root}/inputs/${bootstrap_path}" "${bootstrap_destination}"
    if [[ "$(sha256sum "${bootstrap_destination}" | awk '{print $1}')" != "${bootstrap_sha256}" ]]; then
      echo "stored Conda bootstrap package does not match the release train: ${bootstrap_filename}" >&2
      exit 1
    fi
  done
fi

# Wheel rows, and Maven rows that carry a Python version, get the train's wheel lock as their constraints.
wheel_constraint="$(bash "${script_directory}/wheel-constraint.sh" \
  "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" \
  "${RELEASE_CANDIDATE_PYTHON_VERSION:-}" \
  "${lock_source}" \
  "${wheel_platform}" \
  "${cuda_major}" \
  "${root}" \
  "${workspace}/wheel-constraints.txt")"
# The scheduler binds each repository to one exact GitHub run.  Candidate
# references are append-only across retries, so consuming that binding avoids
# accidentally mixing a prior failed attempt into this build's dependencies.
scheduler_state="${workspace}/scheduler-state.json"
if ! aws s3 cp --no-progress "${root}/scheduler-state.json" "${scheduler_state}" 2>/dev/null; then
  printf '{"workflow_runs":{}}\n' >"${scheduler_state}"
fi

# Train records are metadata, not package payloads. Each one names canonical
# reusable release bytes plus an attempt-specific catalog/provenance envelope.
# Resolve its bundle descriptors before downloading only the catalog envelopes
# needed to choose build dependencies.
aws s3 cp --no-progress "${root}/" "${manifests}" --recursive --exclude '*' --include '*/bundle-reference.*.json'
# Rows of this run that reused an earlier run's output say so here; see
# reference-binding.sh for what such a binding must match to count.
reuse_bindings="${workspace}/reuse-bindings"
aws s3 cp --no-progress "${root}/" "${reuse_bindings}" --recursive --exclude '*' \
  --include "*/reuse-bindings/${GITHUB_RUN_ID:?current GitHub run ID is required}/*.json"
# train_references.py keeps the references of the repositories this row may install from, decides each with
# reference-binding.sh, keeps the newest bound attempt of each artifact, and fetches their catalogs in parallel
# (26.12 release run 46094059402 spent about 150 s here fetching every repository's catalogs one at a time).
SCHEDULER_STATE="${scheduler_state}" REUSE_BINDINGS="${reuse_bindings}" \
  python3 "${script_directory}/train_references.py" \
  --references "${manifests}" \
  --train "${workspace}/release-train.json" \
  --target-unit "${candidate_unit_id}" \
  --family "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" \
  --output "${workspace}/catalog-records.json"

repository="${producer_repository##*/}"
target_unit="${candidate_unit_id}"
selected="${workspace}/selected-artifacts.json"
upstream_inputs="${workspace}/upstream-inputs.json"
candidate_source_inputs="${workspace}/candidate-source-inputs.json"
bash "${script_directory}/write-source-inputs.sh" \
  --train "${workspace}/release-train.json" \
  --output "${candidate_source_inputs}" \
  --target-unit "${target_unit}"
# row_key_inputs.py is shared with the reuse plan, which computes the same build
# inputs for rows before they start. The receipt digests it takes from the train
# are the ones verified against the downloaded receipts above.
python3 "${script_directory}/row_key_inputs.py" build-inputs \
  --train "${workspace}/release-train.json" \
  --source-inputs "${candidate_source_inputs}" >"${candidate_build_inputs}"
if [[ -n "${image_preflight_file}" ]]; then
  image_preflight_inputs="${workspace}/candidate-build-inputs.image-preflight.json"
  python3 "${script_directory}/attach_image_preflight.py" \
    --base-inputs "${candidate_build_inputs}" \
    --release-train "${workspace}/release-train.json" \
    --preflight "${image_preflight_file}" \
    --consumer-id "${image_preflight_consumer}" \
    --runtime-image-reference "${runtime_image_reference}" \
    --unit-id "${candidate_unit_id}" \
    --family "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" \
    --repository "${repository}" \
    --source-sha "${producer_sha}" \
    --arch "${RELEASE_CANDIDATE_ARCH}" \
    --cuda-version "${RELEASE_CANDIDATE_CUDA_VERSION}" \
    --python-version "${RELEASE_CANDIDATE_PYTHON_VERSION}" \
    >"${image_preflight_inputs}"
  mv "${image_preflight_inputs}" "${candidate_build_inputs}"
fi


# The packages this row installs: its family, platform, CUDA major, Python and
# architecture. upstream_selection.py is shared with the reuse plan, so both
# compute the row's reuse key from the same packages (plans/per-row-reuse.md, 4b).
python3 "${script_directory}/upstream_selection.py" \
  --train "${workspace}/release-train.json" \
  --records "${workspace}/catalog-records.json" \
  --target-unit "${target_unit}" \
  --family "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" \
  --arch "${RELEASE_CANDIDATE_ARCH}" \
  --cuda-major "${cuda_major}" \
  --python-version "${RELEASE_CANDIDATE_PYTHON_VERSION:-}" \
  >"${selected}"

if [[ "$(jq 'length' "${selected}")" -eq 0 ]]; then
  # A root node has no upstream candidate packages. Its own C++/Python
  # intermediate artifacts are still served by the exact-name wrapper below.
  echo "no upstream candidate package dependencies declared for ${target_unit}"
fi

# Canonical candidate storage preserves the producer's bundle-relative layout
# without tying dependency retrieval to a GitHub run attempt. The helper checks
# every location first, then fetches several packages at a time, and places each
# only once its bytes match the catalog sha256.
if jq -e 'any(.[]; (.path | endswith(".tar.gz")) and .package.ecosystem == "maven")' "${selected}" >/dev/null; then
  maven_repository="${workspace}/maven-repository"
fi
python3 "${script_directory}/download_upstream.py" \
  --selected "${selected}" \
  --bucket "${RELEASE_CANDIDATE_BUCKET}" \
  --channel "${channel}" \
  --wheelhouse "${wheelhouse}" \
  --workspace "${workspace}" \
  --family "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" \
  --prepare-conda-channel "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" \
  ${maven_repository:+--maven-repository "${maven_repository}"}

# The uploader uses this lock as part of the repository build-input digest. It
# records only the exact upstream package bytes materialized for this matrix
# (every selected package was downloaded and verified above), never their GitHub
# execution IDs. row_key_inputs.py gives it the same canonical order the reuse
# plan uses.
python3 "${script_directory}/row_key_inputs.py" upstream --selected "${selected}" >"${upstream_inputs}"

# The row's reuse key, computed once here from exactly the inputs above, the
# train's tooling and the image the row runs in (RELEASE_CANDIDATE_RUNTIME_IMAGE,
# exported by the release entrypoint's image check) and the build the row runs
# (row-entrypoint and row-identity). Its upload files the row
# under this key, and an in-row reuse check looks it up. A row without a
# digest-pinned candidate image gets no key and is never indexed or reused.
#
# A candidate CI image row (RELEASE_CANDIDATE_IMAGE_ROW, its matrix row) is keyed
# from its image inputs instead: its base images by digest from the train, the
# refresh generation, the build policy and the tooling repositories
# (plans/per-row-reuse.md, 4a). A train that records no base digests gives it no key.
row_reuse_key_file="${workspace}/row-reuse-key.json"
key_build_inputs="${candidate_build_inputs}"
image_row="${RELEASE_CANDIDATE_IMAGE_ROW:-}"
if [[ -n "${image_row}" ]]; then
  if [[ "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "container" ]]; then
    echo "an image row is given only for a container row" >&2
    exit 1
  fi
  key_build_inputs="${workspace}/image-key-inputs.json"
  python3 "${script_directory}/row_key_inputs.py" image-inputs \
    --train "${workspace}/release-train.json" --image-row "${image_row}" >"${key_build_inputs}"
fi
# A package row's key holds the lock records it reads, not the train's whole
# locks receipt (release run 49716246251 rebuilt every row after a relock that
# changed none of most rows' locks). row_key_inputs.py chooses them from the row
# alone, as the reuse plan does; the reads below are what this setup actually
# read, and one the row's family doesn't cover fails instead of going unkeyed.
row_locks_file=""
if [[ "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "container" && -n "${RELEASE_CANDIDATE_ROW_ENTRYPOINT:-}" ]]; then
  row_lock_reads=()
  if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" == "true" ]]; then
    row_lock_reads+=(--reads bootstrap_conda)
    if [[ "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "docs" && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "maven" ]]; then
      row_lock_reads+=(--reads conda)
    fi
  fi
  if [[ -n "${wheel_constraint}" ]]; then
    row_lock_reads+=(--reads wheel)
  fi
  row_locks_file="${workspace}/row-locks.json"
  python3 "${script_directory}/row_key_inputs.py" row-locks \
    --locks "${lock_source}" \
    --repository "${producer_repository}" \
    --family "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" \
    --arch "${RELEASE_CANDIDATE_ARCH}" \
    --cuda-version "${RELEASE_CANDIDATE_CUDA_VERSION}" \
    --python-version "${RELEASE_CANDIDATE_PYTHON_VERSION:-}" \
    "${row_lock_reads[@]}" >"${row_locks_file}"
elif [[ -n "${RELEASE_CANDIDATE_ROW_MATRIX:-}" && -n "${RELEASE_CANDIDATE_ROW_ENTRYPOINT:-}" ]]; then
  # A runner-built docker row holds its own image locks the same way, not the receipt's digest (release run
  # 51140599647 rebuilt all four docker rows when only the lock index's solve-cache record had changed).
  row_locks_file="${workspace}/row-locks.json"
  python3 "${script_directory}/row_key_inputs.py" image-locks \
    --locks "${lock_source}" \
    --arch "${RELEASE_CANDIDATE_ARCH}" \
    --cuda-version "${RELEASE_CANDIDATE_CUDA_VERSION}" \
    --python-version "${RELEASE_CANDIDATE_PYTHON_VERSION:-}" >"${row_locks_file}"
fi
row_reuse_key=""
if [[ -s "${key_build_inputs}" ]]; then
  row_reuse_key="$(python3 "${script_directory}/row_reuse_key.py" \
    --producer-repository "${producer_repository}" \
    --producer-sha "${producer_sha}" \
    --unit "${candidate_unit_id}" \
    --family "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" \
    --arch "${RELEASE_CANDIDATE_ARCH}" \
    --cuda-version "${RELEASE_CANDIDATE_CUDA_VERSION}" \
    --python-version "${RELEASE_CANDIDATE_PYTHON_VERSION:-}" \
    --implementation-revisions "${build_implementation_revisions}" \
    --runtime-image "${RELEASE_CANDIDATE_RUNTIME_IMAGE:-}" \
    --row-entrypoint "${RELEASE_CANDIDATE_ROW_ENTRYPOINT:-}" \
    --row-identity "${RELEASE_CANDIDATE_ROW_IDENTITY:-}" \
    --image-row "${image_row}" \
    --row-matrix "${RELEASE_CANDIDATE_ROW_MATRIX:-}" \
    --build-inputs "${key_build_inputs}" \
    --upstream-inputs "${upstream_inputs}" \
    ${row_locks_file:+--row-locks "${row_locks_file}"} \
    --output "${row_reuse_key_file}")"
else
  echo "no reuse key: the release train records no base image digests for this image" >&2
fi

index_candidate_conda_channel() {
  bash "${script_directory}/index-conda-channel.sh" "${channel}"
}

if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" == "true" ]]; then
  index_candidate_conda_channel
fi

original_download="$(command -v rapids-download-from-github || true)"
original_rattler="$(command -v rapids-rattler-channel-string || true)"
original_rattler_build="$(command -v rattler-build || true)"
original_cmake="$(command -v cmake || true)"
if [[ -z "${original_download}" ]]; then
  echo "RAPIDS gha-tools must be installed before candidate dependency setup" >&2
  exit 1
fi
if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" == "true" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "container" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "docs" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "maven" \
  && -z "${original_rattler}" ]]; then
  echo "rapids-rattler-channel-string is required for a candidate Conda build" >&2
  exit 1
fi
if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" == "true" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "container" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "docs" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "maven" \
  && -z "${original_rattler_build}" ]]; then
  echo "rattler-build is required for a candidate Conda build" >&2
  exit 1
fi
# A lock metapackage has no payload. Its run constraints are nevertheless part
# of the build/host solve once this package is injected into a recipe. Keeping
# it in the job-local candidate channel avoids publishing CI-only lock packages.
if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" == "true" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "container" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "docs" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "maven" ]]; then
  lock_workspace="${workspace}/train-locks"
  mkdir -p "${lock_workspace}"

  prepare_lock_metapackage() {
    local section="$1"
    local record relative_path expected_sha256 lock_path actual_sha256 constraints package_name recipe activation_script package_script
    record="$(python3 "${script_directory}/select_conda_lock.py" \
      --locks "${lock_source}" \
      --repository "${repository}" \
      --platform "${conda_platform}" \
      --cuda-version "${RELEASE_CANDIDATE_CUDA_VERSION}" \
      --environment "${section}")"
    relative_path="$(jq -r '.path' <<<"${record}")"
    expected_sha256="$(jq -r '.sha256' <<<"${record}")"
    if [[ "${relative_path}" == /* || "${relative_path}" == *".."* || ! "${expected_sha256}" =~ ^[[:xdigit:]]{64}$ ]]; then
      echo "release train contains an unsafe ${section} lock reference" >&2
      exit 1
    fi
    lock_path="${lock_workspace}/${section}-constraints.txt"
    # The enclosing function is called through command substitution. AWS also
    # writes transfer progress to stdout, so keep it out of the captured
    # package name for the later one-line GITHUB_ENV assignment.
    aws s3 cp --no-progress "${root}/inputs/${relative_path}" "${lock_path}" >&2
    actual_sha256="$(sha256sum "${lock_path}" | awk '{print $1}')"
    if [[ "${actual_sha256}" != "${expected_sha256}" ]]; then
      echo "stored ${section} lock does not match the release train" >&2
      exit 1
    fi
    constraints="$(jq -Rsc 'split("\n") | map(select(length > 0))' "${lock_path}")"
    package_name="rapids-release-lock-${RELEASE_CANDIDATE_TRAIN_SHA256:0:12}-${conda_platform}-cuda${cuda_major}-${section}"
    recipe="${lock_workspace}/${section}-recipe.yaml"
    # Rattler-Build activates build and host prefixes in an isolated shell.
    # Compiler activation creates CMAKE_ARGS there, after the outer candidate
    # action has finished. Put the frozen RAPIDS CMake definition in each lock
    # package's late-named activation script so ordinary Conda CMake builds
    # receive it as well as scikit-build-core and PATH-based invocations.
    cmake_definitions="-Drapids-cmake-sha=${rapids_cmake_sha} -DFETCHCONTENT_SOURCE_DIR_RAPIDS-CMAKE=${rapids_cmake_source}"
    activation_script="if [[ \" \${CMAKE_ARGS:-} \" != *\" ${cmake_definitions} \"* ]]; then export CMAKE_ARGS=\"\${CMAKE_ARGS:+\${CMAKE_ARGS} }${cmake_definitions}\"; fi"
    package_script=$'mkdir -p "${PREFIX}/etc/conda/activate.d"\n'
    package_script+="printf '%s\\n' '${activation_script}' > \"\${PREFIX}/etc/conda/activate.d/zz-rapids-release-cmake.sh\""
    jq -n \
      --arg name "${package_name}" \
      --argjson constraints "${constraints}" \
      --arg script "${package_script}" \
      '{schema_version: 1, package: {name: $name, version: "0"}, build: {number: 0, noarch: "generic", script: $script}, requirements: {run_constraints: $constraints}}' \
      >"${recipe}"
    # This function is called through command substitution. Keep Rattler's
    # human build log on stderr so the captured value is exactly the package
    # name, which can safely be written as one GITHUB_ENV assignment.
    "${original_rattler_build}" build --recipe "${recipe}" --output-dir "${channel}" --color never >&2
    printf '%s' "${package_name}"
  }

    lock_build_package="$(prepare_lock_metapackage build)"
    lock_host_package="$(prepare_lock_metapackage host)"
    variant_record="$(jq -cer 'if has("configuration_path") then {path: .configuration_path, sha256: .configuration_sha256} else .input_variants | {path: .configuration_path, sha256: .configuration_sha256} end' "${variant_source}")"
    variant_path="$(jq -r '.path' <<<"${variant_record}")"
    variant_sha256="$(jq -r '.sha256' <<<"${variant_record}")"
    if [[ "${variant_path}" == /* || "${variant_path}" == *".."* || ! "${variant_sha256}" =~ ^[[:xdigit:]]{64}$ ]]; then
      echo "release train contains an unsafe variant configuration reference" >&2
      exit 1
    fi
    variant_config="${lock_workspace}/train-variants.yaml"
    aws s3 cp --no-progress "${root}/inputs/${variant_path}" "${variant_config}"
    if [[ "$(sha256sum "${variant_config}" | awk '{print $1}')" != "${variant_sha256}" ]]; then
      echo "stored variant configuration does not match the release train" >&2
      exit 1
    fi
  index_candidate_conda_channel
fi

# Apply the checksum-bound system pin policy to this disposable checkout before
# product scripts build or resolve dependencies. Legacy receipts are a no-op.
candidate_checkout="$(git rev-parse --show-toplevel)"
python3 "${script_directory}/apply_dependency_pins.py" \
  --receipt "${variant_source}" \
  --checkout "${candidate_checkout}"

# Repository build scripts already name their same-run intermediate artifact.
# Preserve that interface, but resolve only that exact bundle from candidate S3.
# Capture the family decision now: the generated helper runs later and should
# not need a Conda-only setup variable in a wheel job. The downloader records
# each same-run artifact it hands the build; the upload files that list with
# the row's reuse index entry, and a later reuse check compares it.
same_run_inputs="${workspace}/same-run-inputs.jsonl"
: >"${same_run_inputs}"
{
  printf '%s\n' '#!/usr/bin/env bash'
  printf 'same_run_inputs=%q\n' "${same_run_inputs}"
  printf 'prepare_conda_channel=%q\n' "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}"
  printf 'producer_repository=%q\n' "${producer_repository}"
  printf 'producer_sha=%q\n' "${producer_sha}"
  printf 'helper_directory=%q\n' "${tools}/candidate-helpers"
  tail -n +2 "${script_directory}/download-from-candidate.sh"
} >"${tools}/rapids-download-from-github"
chmod +x "${tools}/rapids-download-from-github"
# The downloader runs later, outside this action; give it the reference checks.
mkdir -p "${tools}/candidate-helpers"
cp "${script_directory}/reference-binding.sh" "${script_directory}/catalog-bundle-key.sh" "${tools}/candidate-helpers/"

# A row with a reuse key can take its artifacts from an earlier complete run
# instead of building them; the release entrypoints run this right after setup
# and skip their build steps on a hit (row_reuse.py).
if [[ -n "${row_reuse_key}" ]]; then
  cp "${script_directory}/row_reuse.py" "${tools}/candidate-helpers/"
  {
    printf '%s\n' '#!/usr/bin/env bash' 'set -euo pipefail'
    printf 'exec python3 %q' "${tools}/candidate-helpers/row_reuse.py"
    printf ' --key %q --key-file %q' "${row_reuse_key}" "${row_reuse_key_file}"
    printf ' --repository %q --train-sha256 %q' "${producer_repository}" "${RELEASE_CANDIDATE_TRAIN_SHA256}"
    printf ' --bucket %q --train-prefix %q' "${RELEASE_CANDIDATE_BUCKET}" "${RELEASE_CANDIDATE_TRAIN_PREFIX}"
    # shellcheck disable=SC2016 # expanded by the wrapper when it runs, not here
    printf ' --run-id "${GITHUB_RUN_ID:?}" --run-attempt "${GITHUB_RUN_ATTEMPT:?}" --github-output "${GITHUB_OUTPUT:?}" "$@"\n'
  } >"${tools}/candidate-row-reuse"
  chmod +x "${tools}/candidate-row-reuse"
fi

# Not every release unit uses CMake.  When it does, shadow `cmake` so the
# repository's existing RAPIDS.cmake bootstrap receives the train-locked
# revision.  Pure-Python jobs remain independent of a CMake installation.
if [[ -n "${original_cmake}" ]]; then
  cp "${script_directory}/cmake.sh" "${tools}/cmake"
  chmod +x "${tools}/cmake"
fi

# rapids-pip-retry runs this instead of `python -m pip`; it drops PIP_BUILD_CONSTRAINT where pip refuses it.
cp "${script_directory}/pip.sh" "${tools}/candidate-pip"
chmod +x "${tools}/candidate-pip"

printf 'RELEASE_CANDIDATE_DEPENDENCY_MANIFESTS=%s\n' "${manifests}" >>"${GITHUB_ENV}"

if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" == "true" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "container" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "docs" \
  && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "maven" ]]; then
cat >"${tools}/rapids-rattler-channel-string" <<'EOF'
#!/usr/bin/env bash
RAPIDS_PREPENDED_CONDA_CHANNELS=("${RAPIDS_CANDIDATE_CONDA_CHANNEL}" "${RAPIDS_PREPENDED_CONDA_CHANNELS[@]:-}")
source "${RAPIDS_CANDIDATE_ORIGINAL_RATTLER_CHANNEL_STRING}"

# Candidate builds must resolve RAPIDS packages only from exact local outputs
# and the train-scoped candidate channel. The standard helper adds the public
# RAPIDS channel, so remove those known defaults and reject any other external
# source that is not conda-forge.
candidate_channels=()
for ((index = 0; index < ${#RATTLER_CHANNELS[@]}; index += 2)); do
  if [[ "${RATTLER_CHANNELS[${index}]}" != "--channel" || -z "${RATTLER_CHANNELS[$((index + 1))]:-}" ]]; then
    echo "candidate build received an invalid Conda channel argument" >&2
    return 1
  fi
  channel="${RATTLER_CHANNELS[$((index + 1))]%/}"
  case "${channel}" in
    rapidsai|rapidsai-nightly|nvidia|https://conda.anaconda.org/rapidsai|https://conda.anaconda.org/rapidsai-nightly|https://conda.anaconda.org/nvidia)
      ;;
    conda-forge|https://conda.anaconda.org/conda-forge|file://*|/*)
      candidate_channels+=(--channel "${channel}")
      ;;
    *)
      echo "candidate build rejected external Conda channel: ${channel}" >&2
      return 1
      ;;
  esac
done
# The train's external components (independently released, pinned exactly by its locks) come from their
# reviewed channel, after conda-forge so strict priority takes nothing from it that conda-forge has.
read -r -a external_channels <<<"${RAPIDS_CANDIDATE_EXTERNAL_CONDA_CHANNELS:-}"
for channel in "${external_channels[@]}"; do
  case "${channel}" in
    rapidsai)
      candidate_channels+=(--channel "${channel}")
      ;;
    *)
      echo "candidate build rejected external component Conda channel: ${channel}" >&2
      return 1
      ;;
  esac
done
RATTLER_CHANNELS=("${candidate_channels[@]}")
export RATTLER_CHANNELS
EOF
chmod +x "${tools}/rapids-rattler-channel-string"
cat >"${tools}/rattler-build" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
arguments=("$@")
if [[ "${arguments[0]:-}" == "build" ]]; then
  for index in "${!arguments[@]}"; do
    if [[ "${arguments[${index}]}" == "--recipe" && -n "${arguments[$((index + 1))]:-}" ]]; then
      arguments[$((index + 1))]="$(python3 "${RAPIDS_CANDIDATE_RECIPE_PATCHER}" \
        --recipe "${arguments[$((index + 1))]}" \
        --build-lock "${RAPIDS_CANDIDATE_BUILD_LOCK_PACKAGE}" \
        --host-lock "${RAPIDS_CANDIDATE_HOST_LOCK_PACKAGE}" \
        --rapids-cmake-sha "${RAPIDS_CANDIDATE_RAPIDS_CMAKE_SHA}" \
        --rapids-cmake-source "${RAPIDS_CANDIDATE_RAPIDS_CMAKE_SOURCE}" \
        --variant-config "${RAPIDS_CANDIDATE_RATTLER_VARIANT_CONFIG}")"
      arguments+=(--ignore-recipe-variants --variant-config "${RAPIDS_CANDIDATE_RATTLER_VARIANT_CONFIG}")
      # Match the frozen planner's build-number variant for recipes that use it.
      recipe_file="${arguments[$((index + 1))]}"
      if [[ -d "${recipe_file}" ]]; then
        recipe_file="${recipe_file}/recipe.yaml"
      fi
      if grep -Fq 'GIT_DESCRIBE_NUMBER' "${recipe_file}"; then
        arguments+=(--variant GIT_DESCRIBE_NUMBER=0)
      fi
      break
    fi
  done
fi
if [[ "${arguments[0]:-}" == "build" && -n "${PACKAGE_ESCROW_SNAPSHOT:-}" ]]; then
  # rattler-build reads no PIXI_HOME/config.toml, so the escrow's conda mirrors reach it only as --config-file.
  # Without it, a build resolved straight from conda.anaconda.org and the escrow served nothing. Every remote
  # channel must be one the escrow mirrors; a local channel (the candidate and lock channels) is read as it is.
  escrow_config="${PACKAGE_ESCROW_RATTLER_CONFIG:-}"
  if [[ -z "${escrow_config}" || ! -f "${escrow_config}" ]]; then
    echo "candidate build has a package escrow but no escrow mirror configuration at '${escrow_config}'" >&2
    exit 1
  fi
  read -r -a escrow_channels <<<"${PACKAGE_ESCROW_CONDA_CHANNELS:-}"
  for ((index = 1; index < ${#arguments[@]}; index++)); do
    argument="${arguments[${index}]}"
    case "${argument}" in
      --config-file|--config-file=*|--no-config)
        echo "candidate build with a package escrow refuses ${argument%%=*}: its Conda configuration is the escrow's" >&2
        exit 1
        ;;
      --channel|-c)
        channel="${arguments[$((index + 1))]:-}"
        index=$((index + 1))
        ;;
      --channel=*)
        channel="${argument#--channel=}"
        ;;
      *)
        continue
        ;;
    esac
    channel="${channel%/}"
    case "${channel}" in
      /*|file://*)
        continue
        ;;
    esac
    name="${channel#https://conda.anaconda.org/}"
    escrowed=false
    for mirrored in ${escrow_channels[@]+"${escrow_channels[@]}"}; do
      if [[ "${name}" == "${mirrored}" ]]; then
        escrowed=true
      fi
    done
    if [[ "${escrowed}" != true ]]; then
      echo "candidate build Conda channel '${channel}' is not in the package escrow (escrowed: ${PACKAGE_ESCROW_CONDA_CHANNELS:-none})" >&2
      exit 1
    fi
  done
  arguments+=(--config-file "${escrow_config}")
fi
if [[ "${arguments[0]:-}" == "build" ]]; then
  # Builds run at once in one job (cudf's noarch script runs three) unpacked the same packages into one shared
  # rattler cache and failed: "failed to remove existing cache directory ... Directory not empty (os error 39)"
  # (release build 50572071570). Each build unpacks into its own cache, removed when the build ends.
  package_cache="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/rattler-cache.XXXXXX")"
  trap 'rm -rf "${package_cache}"' EXIT
  status=0
  RATTLER_CACHE_DIR="${package_cache}" "${RAPIDS_CANDIDATE_ORIGINAL_RATTLER_BUILD}" "${arguments[@]}" || status=$?
  exit "${status}"
fi
exec "${RAPIDS_CANDIDATE_ORIGINAL_RATTLER_BUILD}" "${arguments[@]}"
EOF
chmod +x "${tools}/rattler-build"
fi

{
  printf 'RELEASE_CANDIDATE_BUCKET=%s\n' "${RELEASE_CANDIDATE_BUCKET}"
  printf 'RELEASE_CANDIDATE_TRAIN_PREFIX=%s\n' "${RELEASE_CANDIDATE_TRAIN_PREFIX}"
  printf 'RELEASE_CANDIDATE_TRAIN_SHA256=%s\n' "${RELEASE_CANDIDATE_TRAIN_SHA256}"
  printf 'RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REVISIONS=%s\n' "${build_implementation_revisions}"
  printf 'RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REPOSITORIES=%s\n' "${build_implementation_repositories}"
  printf 'RELEASE_CANDIDATE_GHA_TOOLS_REVISION=%s\n' "${actual_gha_tools_revision}"
  # A row's upload must read the train's escrow snapshot; see upload-candidate-s3.sh.
  printf 'RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY=false\n'
  printf 'RELEASE_CANDIDATE_UPSTREAM_INPUTS=%s\n' "${upstream_inputs}"
  printf 'RELEASE_CANDIDATE_BUILD_INPUTS=%s\n' "${candidate_build_inputs}"
  printf 'RELEASE_CANDIDATE_SOURCE_INPUTS=%s\n' "${candidate_source_inputs}"
  printf 'RELEASE_CANDIDATE_SOURCE_MANIFEST=%s\n' "${source_manifest}"
  printf 'RAPIDS_RELEASE_CANDIDATE_TRAIN_FILE=%s\n' "${workspace}/release-train.json"
  unit_versions="$(jq -ceS '
    (.version_contract // {}) as $contract
    | if ($contract | type) != "object"
      then error("version_contract must be an object")
      elif (($contract.package_versions // {}) | type) != "object"
        or (($contract.unit_package_versions // {}) | type) != "object"
        then error("package version maps must be objects")
      elif ((($contract.package_versions // {}) + ($contract.unit_package_versions // {}))
        | all(to_entries[]; (.key | type) == "string" and (.value | type) == "string" and (.value | length) > 0))
        then {package_versions: ($contract.package_versions // {}), unit_package_versions: ($contract.unit_package_versions // {})}
      else error("package version maps contain invalid entries")
      end
  ' "${workspace}/release-train.json")" || {
    echo "release train contains an invalid frozen package version contract" >&2
    exit 1
  }
  printf 'RAPIDS_RELEASE_CANDIDATE_UNIT_VERSIONS=%s\n' "${unit_versions}"
  printf 'RAPIDS_RELEASE_CANDIDATE_VERSION=%s\n' "${candidate_release_version}"
  printf 'RAPIDS_RELEASE_CANDIDATE_UNIT_VERSION=%s\n' "${candidate_unit_version}"
  if [[ -n "${maven_repository:-}" ]]; then
    printf 'MAVEN_LOCAL_REPO=%s\n' "${maven_repository}"
    maven_opts="${MAVEN_OPTS:-}"
    if [[ -n "${maven_opts}" ]]; then
      maven_opts+=" "
    fi
    printf 'MAVEN_OPTS=%s-Dmaven.repo.local=%s\n' "${maven_opts}" "${maven_repository}"
  fi
  printf 'RAPIDS_RELEASE_CANDIDATE_SCCACHE=%s\n' "${candidate_sccache}"
  # Rattler installs CMake in its isolated prefixes, so this train value must
  # be available to the recipe patcher even when CMake is absent from the
  # outer workflow container at setup time.
  printf 'RAPIDS_CANDIDATE_RAPIDS_CMAKE_SHA=%s\n' "${rapids_cmake_sha}"
  printf 'RAPIDS_CANDIDATE_RAPIDS_CMAKE_SOURCE=%s\n' "${rapids_cmake_source}"
  printf 'SKBUILD_CMAKE_DEFINE=%s\n' "${skbuild_cmake_define}"
  if [[ -n "${original_cmake}" ]]; then
    printf 'RAPIDS_CANDIDATE_ORIGINAL_CMAKE=%s\n' "${original_cmake}"
  fi
  if [[ "${RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL}" == "true" ]]; then
    printf 'RAPIDS_CANDIDATE_CONDA_CHANNEL=%s\n' "${channel}"
    if [[ "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "container" \
    && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "docs" \
    && "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" != "maven" ]]; then
      printf 'RAPIDS_CANDIDATE_ORIGINAL_RATTLER_CHANNEL_STRING=%s\n' "${original_rattler}"
      printf 'RAPIDS_CANDIDATE_EXTERNAL_CONDA_CHANNELS=%s\n' "${external_conda_channels}"
      printf 'RAPIDS_CANDIDATE_ORIGINAL_RATTLER_BUILD=%s\n' "${original_rattler_build}"
      printf 'RAPIDS_CANDIDATE_RECIPE_PATCHER=%s\n' "${IMPLEMENTATION_PATH}/patch_recipe.py"
      printf 'RAPIDS_CANDIDATE_BUILD_LOCK_PACKAGE=%s\n' "${lock_build_package}"
      printf 'RAPIDS_CANDIDATE_HOST_LOCK_PACKAGE=%s\n' "${lock_host_package}"
      printf 'RAPIDS_CANDIDATE_RATTLER_VARIANT_CONFIG=%s\n' "${variant_config}"
    fi
  fi
  # uv reads neither PIP_CONSTRAINT nor PIP_FIND_LINKS; without these it resolves RAPIDS wheels from its indexes.
  if [[ -n "${wheel_constraint}" ]]; then
    printf 'PIP_CONSTRAINT=%s\n' "${wheel_constraint}"
    # pip takes the build tools of an isolated build from this one only.
    printf 'PIP_BUILD_CONSTRAINT=%s\n' "${wheel_constraint}"
    printf 'RAPIDS_PIP_EXE=%s\n' "${tools}/candidate-pip"
    printf 'UV_CONSTRAINT=%s\n' "${wheel_constraint}"
  fi
  printf 'PIP_FIND_LINKS=%s\n' "${wheelhouse}${PIP_FIND_LINKS:+ ${PIP_FIND_LINKS}}"
  printf 'UV_FIND_LINKS=%s\n' "${wheelhouse}${UV_FIND_LINKS:+,${UV_FIND_LINKS}}"
  printf 'RELEASE_CANDIDATE_SAME_RUN_INPUTS=%s\n' "${same_run_inputs}"
  if [[ -n "${row_reuse_key}" ]]; then
    printf 'RELEASE_CANDIDATE_ROW_REUSE_KEY=%s\n' "${row_reuse_key}"
    printf 'RELEASE_CANDIDATE_ROW_REUSE_KEY_FILE=%s\n' "${row_reuse_key_file}"
  fi
} >>"${GITHUB_ENV}"
printf '%s\n' "${gha_tools_directory}/tools" >>"${GITHUB_PATH}"
printf '%s\n' "${tools}" >>"${GITHUB_PATH}"
