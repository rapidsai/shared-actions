#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

# Candidate dependencies remain train-scoped and private.  We first retrieve
# the small release train and catalog envelopes, then download only files for
# the current unit's declared *build* prerequisites.  In particular, this must
# never turn all completed candidate outputs into a shared package channel.
set -euo pipefail

script_directory="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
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
for value in RELEASE_CANDIDATE_ARCH RELEASE_CANDIDATE_CUDA_VERSION; do
  require_value "${value}" "${!value:-}"
done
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
workspace="${RUNNER_TEMP}/release-candidate-dependencies"
wheelhouse="${workspace}/wheelhouse"
# PIP_FIND_LINKS separates locations with whitespace and UV_FIND_LINKS with commas.
if [[ "${wheelhouse}" =~ [,[:space:]] ]]; then
  echo "candidate wheelhouse path must not contain a comma or whitespace: ${wheelhouse}" >&2
  exit 1
fi
tools="${workspace}/tools"
manifests="${workspace}/catalog-manifests"
mkdir -p "${wheelhouse}" "${tools}" "${manifests}"

# The train is the authorization boundary.  A missing record means the
# coordinator did not stage this candidate correctly; guessing from S3 paths
# would make unrelated outputs available to the job.
aws s3 cp --no-progress "${root}/release-train.json" "${workspace}/release-train.json"
actual_train_sha256="$(jq -cSj 'del(.train_sha256)' "${workspace}/release-train.json" | sha256sum | awk '{print $1}')"
if [[ "${actual_train_sha256}" != "${RELEASE_CANDIDATE_TRAIN_SHA256}" ]]; then
  echo "stored release train does not match RELEASE_CANDIDATE_TRAIN_SHA256" >&2
  exit 1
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

original_cmake="$(command -v cmake || true)"
# Not every release unit uses CMake.  When it does, shadow `cmake` so the
# repository's existing RAPIDS.cmake bootstrap receives the train-locked
# revision.  Pure-Python jobs remain independent of a CMake installation.
if [[ -n "${original_cmake}" ]]; then
  cp "${script_directory}/cmake.sh" "${tools}/cmake"
  chmod +x "${tools}/cmake"
fi

{
  printf 'RELEASE_CANDIDATE_BUCKET=%s\n' "${RELEASE_CANDIDATE_BUCKET}"
  printf 'RELEASE_CANDIDATE_TRAIN_PREFIX=%s\n' "${RELEASE_CANDIDATE_TRAIN_PREFIX}"
  printf 'RELEASE_CANDIDATE_TRAIN_SHA256=%s\n' "${RELEASE_CANDIDATE_TRAIN_SHA256}"
  printf 'RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REVISIONS=%s\n' "${build_implementation_revisions}"
  printf 'RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REPOSITORIES=%s\n' "${build_implementation_repositories}"
  printf 'RELEASE_CANDIDATE_GHA_TOOLS_REVISION=%s\n' "${actual_gha_tools_revision}"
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
  printf 'RAPIDS_RELEASE_CANDIDATE_SCCACHE=%s\n' "${candidate_sccache}"
  # Rattler installs CMake in its isolated prefixes, so this train value must
  # be available to the recipe patcher even when CMake is absent from the
  # outer workflow container at setup time.
  printf 'RAPIDS_RELEASE_CANDIDATE_RAPIDS_CMAKE_SHA=%s\n' "${rapids_cmake_sha}"
  printf 'RAPIDS_RELEASE_CANDIDATE_RAPIDS_CMAKE_SOURCE=%s\n' "${rapids_cmake_source}"
  printf 'SKBUILD_CMAKE_DEFINE=%s\n' "${skbuild_cmake_define}"
  if [[ -n "${original_cmake}" ]]; then
    printf 'RAPIDS_RELEASE_CANDIDATE_ORIGINAL_CMAKE=%s\n' "${original_cmake}"
  fi
} >>"${GITHUB_ENV}"
printf '%s\n' "${gha_tools_directory}/tools" >>"${GITHUB_PATH}"
printf '%s\n' "${tools}" >>"${GITHUB_PATH}"
