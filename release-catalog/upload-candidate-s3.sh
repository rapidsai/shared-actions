#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

# Upload only the files declared by the generated catalog document. GitHub
# Actions retains logs and this receipt, but never a second release-artifact
# copy. Conditional S3 writes make reruns safe: an existing object is accepted
# only when its checksum exactly matches the byte about to be uploaded.
set -euo pipefail

require_value() {
  local name="$1"
  local value="$2"
  if [[ -z "${value}" || "${value}" == *$'\n'* || "${value}" == *$'\r'* ]]; then
    echo "${name} must be a non-empty single-line string" >&2
    exit 1
  fi
}

safe_prefix() {
  local prefix="$1"
  [[ "${prefix}" != /* && "${prefix}" != */ && "${prefix}" != *'//' && "${prefix}" != *'..'* ]]
}

for value in RELEASE_ARTIFACT_DIRECTORY RELEASE_CANDIDATE_BUCKET RELEASE_CANDIDATE_CONTENT_PREFIX RELEASE_CANDIDATE_TRAIN_PREFIX RELEASE_CANDIDATE_TRAIN_SHA256 RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REVISIONS RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REPOSITORIES RELEASE_CANDIDATE_GHA_TOOLS_REVISION RELEASE_CANDIDATE_CATALOG_SHARED_ACTIONS_REPOSITORY RELEASE_CANDIDATE_CATALOG_SHARED_ACTIONS_REVISION RELEASE_CANDIDATE_BUILD_INPUTS RELEASE_CANDIDATE_SOURCE_INPUTS RELEASE_SOURCE_ARTIFACT_NAME GITHUB_REPOSITORY; do
  require_value "${value}" "${!value:-}"
done
producer_repository="${RELEASE_CANDIDATE_PRODUCER_REPOSITORY:-${GITHUB_REPOSITORY}}"
if [[ ! "${producer_repository}" =~ ^[^/]+/[^/]+$ ]]; then
  echo "GITHUB_REPOSITORY must use owner/repository format" >&2
  exit 1
fi
repository_name="${producer_repository##*/}"
if [[ -n "${RAPIDS_DATETIME_STRING:-}" && ! "${RAPIDS_DATETIME_STRING}" =~ ^[0-9]{12}$ ]]; then
  echo "RAPIDS_DATETIME_STRING must use YYMMDDhhmmss format" >&2
  exit 1
fi
if [[ ! "${RELEASE_CANDIDATE_TRAIN_SHA256}" =~ ^[[:xdigit:]]{64}$ ]]; then
  echo "RELEASE_CANDIDATE_TRAIN_SHA256 must be a SHA-256 hex digest" >&2
  exit 1
fi
build_implementation_revisions="$(jq -ceS '
  . as $revisions
  | if ($revisions | type) != "object" then error("build implementation revisions must be an object")
  elif (["gha-tools", "shared-actions", "shared-workflows"] | all(.[]; . as $name | $revisions | has($name))) | not
    then error("missing required build implementation revision")
  elif ($revisions | all(to_entries[]; (.key | type) == "string" and (.value | type) == "string" and (.value | test("^[0-9a-f]{40}$"))))
    then $revisions
  else error("invalid build implementation revision")
  end
' <<<"${RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REVISIONS}")" || {
  echo "RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REVISIONS is invalid" >&2
  exit 1
}
build_implementation_repositories="$(jq -ceS '
  . as $repositories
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
' <<<"${RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REPOSITORIES}")" || {
  echo "RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REPOSITORIES is invalid" >&2
  exit 1
}
frozen_shared_actions_repository="$(jq -r '."shared-actions"' <<<"${build_implementation_repositories}")"
if [[ "${RELEASE_CANDIDATE_CATALOG_SHARED_ACTIONS_REPOSITORY}" != "${frozen_shared_actions_repository}" ]]; then
  echo "release catalog action repository does not match the frozen release train" >&2
  exit 1
fi
if [[ "${RELEASE_CANDIDATE_CATALOG_SHARED_ACTIONS_REVISION}" != "$(jq -r '."shared-actions"' <<<"${build_implementation_revisions}")" ]]; then
  echo "release catalog shared-actions revision does not match the frozen release train" >&2
  exit 1
fi
if [[ "${RELEASE_CANDIDATE_GHA_TOOLS_REVISION}" != "$(jq -r '."gha-tools"' <<<"${build_implementation_revisions}")" ]]; then
  echo "gha-tools revision does not match the frozen release train" >&2
  exit 1
fi
if [[ ! "${RELEASE_SOURCE_ARTIFACT_NAME}" =~ ^[A-Za-z0-9_-]+$ ]]; then
  echo "RELEASE_SOURCE_ARTIFACT_NAME must contain only letters, numbers, underscores, and hyphens" >&2
  exit 1
fi
if ! safe_prefix "${RELEASE_CANDIDATE_CONTENT_PREFIX}" || ! safe_prefix "${RELEASE_CANDIDATE_TRAIN_PREFIX}"; then
  echo "candidate content and train prefixes must be safe, relative S3 prefixes" >&2
  exit 1
fi
if [[ ! -f "${RELEASE_CANDIDATE_BUILD_INPUTS}" ]]; then
  echo "RELEASE_CANDIDATE_BUILD_INPUTS does not name a readable candidate input record" >&2
  exit 1
fi
if [[ ! -f "${RELEASE_CANDIDATE_SOURCE_INPUTS}" ]]; then
  echo "RELEASE_CANDIDATE_SOURCE_INPUTS does not name a readable source input record" >&2
  exit 1
fi
# Train-inputs-only setup (a job that builds and installs nothing, such as docker's
# multiarch manifest job) says so here. Such a job has no upstream inputs or row
# reuse key and reads no package escrow; it is refused if it shows any of them.
train_inputs_only="${RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY:-false}"
if [[ "${train_inputs_only}" != "true" && "${train_inputs_only}" != "false" ]]; then
  echo "RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY must be true or false" >&2
  exit 1
fi
if [[ "${train_inputs_only}" == "true" ]]; then
  if [[ -n "${PACKAGE_ESCROW_SNAPSHOT:-}" ]]; then
    echo "a train-inputs-only job installs nothing, but it read package escrow snapshot '${PACKAGE_ESCROW_SNAPSHOT}'" >&2
    exit 1
  fi
  if [[ -n "${RELEASE_CANDIDATE_UPSTREAM_INPUTS:-}" ]]; then
    echo "a train-inputs-only job has no upstream inputs" >&2
    exit 1
  fi
  if [[ -n "${RELEASE_CANDIDATE_ROW_REUSE_KEY:-}" ]]; then
    echo "a train-inputs-only job has no row reuse key" >&2
    exit 1
  fi
fi
# A row reuse key from dependency setup must match its record before anything is
# uploaded; the index entry under it is written last.
row_reuse_key="${RELEASE_CANDIDATE_ROW_REUSE_KEY:-}"
row_reuse_key_file="${RELEASE_CANDIDATE_ROW_REUSE_KEY_FILE:-}"
if [[ -n "${row_reuse_key}" ]] && [[ ! "${row_reuse_key}" =~ ^[0-9a-f]{64}$ || ! -f "${row_reuse_key_file}" \
  || "$(sha256sum "${row_reuse_key_file}" | awk '{print $1}')" != "${row_reuse_key}" ]]; then
  echo "RELEASE_CANDIDATE_ROW_REUSE_KEY does not match its key record" >&2
  exit 1
fi
# The same-run artifacts the row consumed, as the downloader recorded them. A
# later run reuses the row only if it has the same digests for them.
same_run_inputs_json='[]'
if [[ -n "${row_reuse_key}" ]]; then
  same_run_inputs_file="${RELEASE_CANDIDATE_SAME_RUN_INPUTS:-}"
  if [[ ! -f "${same_run_inputs_file}" ]] || ! same_run_inputs_json="$(jq -cs '
      if all(.[]; type == "object" and (keys == ["artifact", "build_input_digest"])
        and (.artifact | type == "string" and test("^[A-Za-z0-9_.-]+$"))
        and (.build_input_digest | type == "string" and test("^[0-9a-f]{64}$")))
      then unique else error("malformed") end' "${same_run_inputs_file}")"; then
    echo "a keyed row needs the same-run input record its downloader wrote (RELEASE_CANDIDATE_SAME_RUN_INPUTS)" >&2
    exit 1
  fi
fi
bundle_root="$(realpath "${RELEASE_ARTIFACT_DIRECTORY}")"
entries_name="release-catalog-entries.${RELEASE_SOURCE_ARTIFACT_NAME}.json"
entries_path="${bundle_root}/${entries_name}"
if [[ ! -f "${entries_path}" ]]; then
  echo "release catalog entries are missing: ${entries_path}" >&2
  exit 1
fi

validation_directory="$(mktemp -d)"
train_path="${validation_directory}/release-train.json"
aws s3 cp --no-progress \
  "s3://${RELEASE_CANDIDATE_BUCKET}/${RELEASE_CANDIDATE_TRAIN_PREFIX}/${RELEASE_CANDIDATE_TRAIN_SHA256}/release-train.json" \
  "${train_path}"
actual_train_sha256="$(jq -cSj 'del(.train_sha256)' "${train_path}" | sha256sum | awk '{print $1}')"
if [[ "${actual_train_sha256}" != "${RELEASE_CANDIDATE_TRAIN_SHA256}" ]]; then
  echo "stored release train does not match RELEASE_CANDIDATE_TRAIN_SHA256" >&2
  exit 1
fi
# package-escrow-proxy/start.sh exports the snapshot this job read. A row may
# upload only if it read exactly the snapshot its train names: one that
# bypassed the escrow, or read another snapshot, built from other packages. A
# train-inputs-only job read none (checked above) and installed nothing, so the
# train's snapshot does not apply to it (release run 50162321537).
escrow_snapshot="${PACKAGE_ESCROW_SNAPSHOT:-}"
train_escrow_snapshot="$(jq -r '.package_escrow.snapshot // ""' "${train_path}")"
if [[ -n "${escrow_snapshot}" && ! "${escrow_snapshot}" =~ ^[0-9a-f]{64}$ ]]; then
  echo "PACKAGE_ESCROW_SNAPSHOT is not a package escrow snapshot id" >&2
  exit 1
fi
if [[ "${train_inputs_only}" != "true" && "${escrow_snapshot}" != "${train_escrow_snapshot}" ]]; then
  echo "this row read package escrow snapshot '${escrow_snapshot:-none}', but its train names '${train_escrow_snapshot:-none}'" >&2
  exit 1
fi
mapfile -t source_input_targets < <(jq -er '[.entries[].release_catalog_key] | unique | .[]' "${entries_path}")
if [[ "${#source_input_targets[@]}" -eq 0 ]]; then
  echo "release catalog entries contain no package identities" >&2
  exit 1
fi
source_input_arguments=()
for target in "${source_input_targets[@]}"; do
  source_input_arguments+=(--target-unit "${target}")
done
expected_source_inputs_path="${validation_directory}/source-inputs.json"
script_directory="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bash "${script_directory}/../release-candidate-dependencies/write-source-inputs.sh" \
  --train "${train_path}" \
  --output "${expected_source_inputs_path}" \
  "${source_input_arguments[@]}"
expected_source_inputs="$(cat "${expected_source_inputs_path}")"
if ! jq -eS --argjson expected "${expected_source_inputs}" '. == $expected' "${RELEASE_CANDIDATE_SOURCE_INPUTS}" >/dev/null; then
  echo "RELEASE_CANDIDATE_SOURCE_INPUTS does not match the frozen source and build-tool dependencies" >&2
  exit 1
fi
# The versions the row was stamped with, as dependency setup put them in its
# build inputs from this train (row_key_inputs.py). Reuse discovery compares
# them, so a train that changes only versions never reuses old packages.
expected_versions="$(python3 "${script_directory}/../release-candidate-dependencies/row_key_inputs.py" versions \
  --train "${train_path}")" || {
  echo "the release train has no valid versions for candidate build inputs" >&2
  exit 1
}
candidate_build_inputs="$(jq -ceS --argjson repositories "${build_implementation_repositories}" --argjson source_inputs "${expected_source_inputs}" --argjson versions "${expected_versions}" '
  if .schema_version != 1
     or ((keys - ["schema_version", "train_inputs", "build_policy", "build_implementation_repositories", "source_inputs", "versions", "ci_image_preflight"]) | length != 0)
     or (.versions != $versions)
     or ((.train_inputs | type) != "object")
     or ((.train_inputs.lock_receipt_sha256 | type) != "string")
     or ((.train_inputs.lock_receipt_sha256 | test("^[0-9a-f]{64}$")) | not)
     or ((.train_inputs.variant_receipt_sha256 | type) != "string")
     or ((.train_inputs.variant_receipt_sha256 | test("^[0-9a-f]{64}$")) | not)
     or ((.build_policy | type) != "object")
     or ((.build_policy.sccache | type) != "boolean")
     or (.build_implementation_repositories != $repositories)
     or (.source_inputs != $source_inputs)
     or (has("ci_image_preflight") and (
       (.ci_image_preflight | type) != "object"
       or ((.ci_image_preflight | keys | sort) != ["build_input_extension", "preflight_sha256", "runtime_image"])
       or ((.ci_image_preflight.preflight_sha256 | type) != "string")
       or ((.ci_image_preflight.preflight_sha256 | test("^[0-9a-f]{64}$")) | not)
       or ((.ci_image_preflight.build_input_extension | type) != "object")
       or ((.ci_image_preflight.build_input_extension | keys | sort) != ["consumer_id", "consumption_receipt_sha256", "images", "release_unit_id", "request_sha256", "schema_version", "sha256", "source_sha", "train_sha256"])
       or ((.ci_image_preflight.build_input_extension.sha256 | type) != "string")
       or ((.ci_image_preflight.build_input_extension.sha256 | test("^[0-9a-f]{64}$")) | not)
       or ((.ci_image_preflight.runtime_image | type) != "object")
       or ((.ci_image_preflight.runtime_image | keys | sort) != ["identity", "reference", "runnable_manifest_sha256"])
       or ((.ci_image_preflight.runtime_image.runnable_manifest_sha256 | type) != "string")
       or ((.ci_image_preflight.runtime_image.runnable_manifest_sha256 | test("^[0-9a-f]{64}$")) | not)
       or ((.ci_image_preflight.runtime_image.reference | type) != "string")
       or ((.ci_image_preflight.runtime_image.reference | split("@sha256:") | length) != 2)
       or ((.ci_image_preflight.runtime_image.runnable_manifest_sha256 as $digest | (.ci_image_preflight.runtime_image.reference | endswith("@sha256:" + $digest))) | not)
     ))
  then error("candidate build inputs must contain lock, variant, and sccache identities")
  else {
    schema_version: 1,
    train_inputs: {
      lock_receipt_sha256: .train_inputs.lock_receipt_sha256,
      variant_receipt_sha256: .train_inputs.variant_receipt_sha256
    },
    build_policy: {sccache: .build_policy.sccache},
    build_implementation_repositories: .build_implementation_repositories,
    source_inputs: .source_inputs,
    versions: .versions
  } + (if has("ci_image_preflight") then {ci_image_preflight: .ci_image_preflight} else {} end)
  end
' "${RELEASE_CANDIDATE_BUILD_INPUTS}")" || {
  echo "RELEASE_CANDIDATE_BUILD_INPUTS is invalid" >&2
  exit 1
}

# Catalog paths are relative to the build bundle. Reject traversal before an
# S3 key is constructed, even though materialize.sh already validates them.
safe_relative_path() {
  local path="$1"
  [[ -n "${path}" && "${path}" != /* && "${path}" != ../* && "${path}" != */../* && "${path}" != *'/..' ]]
}

# A reusable repository build is keyed only by its declared inputs. Package
# bytes can embed the CI timestamp, so that timestamp is an explicit input.
# The full generated catalog remains an output record and must not determine
# this key.
# A digest names canonical, reusable release bytes. Execution-specific catalog
# context and provenance stay with the train attempt instead of duplicating
# payloads below the canonical artifact namespace.
# The dependency action writes this lock after resolving only the upstream
# package bytes used by the current matrix. Keep run/attempt metadata out of
# it: a downstream rebuild is required when an actual input changes, not when
# an equivalent upstream job is retried.
upstream_inputs_path="${RELEASE_CANDIDATE_UPSTREAM_INPUTS:-}"
if [[ -z "${upstream_inputs_path}" ]]; then
  upstream_dependencies='[]'
elif [[ ! -f "${upstream_inputs_path}" ]]; then
  echo "RELEASE_CANDIDATE_UPSTREAM_INPUTS does not name a readable input lock" >&2
  exit 1
else
  upstream_dependencies="$(jq -ceS '
    if .schema_version != 1 or (.dependencies | type) != "array" then
      error("upstream input lock must contain schema_version 1 and dependencies")
    else
      [.dependencies[]
       | if (((.artifact_key | type) == "string")
            and ((.path | type) == "string")
            and ((.release_catalog_key | type) == "string")
            and ((.sha256 | type) == "string")
            and ((.sha256 | test("^[0-9a-f]{64}$")))
            and ((.producer | type) == "object")
            and ((.producer.repository | type) == "string")
            and ((.producer.sha | type) == "string")
            and ((.producer.sha | test("^[0-9a-f]{40}$")))
            and ((.producer.build_input_digest | type) == "string")
            and ((.producer.build_input_digest | test("^[0-9a-f]{64}$")))
            and ((.package | type) == "object"))
         then {artifact_key, path, release_catalog_key, producer, sha256, package}
         else error("upstream dependency has invalid identity")
         end]
      | unique_by([.release_catalog_key, .artifact_key, .path, .sha256])
      | sort_by(.release_catalog_key, .artifact_key, .path, .sha256)
    end
  ' "${upstream_inputs_path}")" || {
    echo "RELEASE_CANDIDATE_UPSTREAM_INPUTS is invalid" >&2
    exit 1
  }
fi

# Retention selects prior resolved bytes using declared per-variant recipe
# inputs. Derive the descriptor after verifying the frozen train and the
# complete input record supplied by the dependency setup action above.
image_build_inputs_path=""
image_resolution='null'
image_catalog_kind=""
if [[ "${repository_name}" == "ci-imgs" ]]; then
  # One per-arch image (with its recipe descriptor) or one multi-arch index of two images the train describes,
  # which has no recipe of its own; anything else stops here.
  image_catalog_kind="$(python3 "${script_directory}/../release-candidate-dependencies/image_build_inputs.py" \
    --catalog "${entries_path}" --print-kind)"
fi
if [[ "${image_catalog_kind}" == image ]] && jq -e 'has("candidate_image_policy")' "${train_path}" >/dev/null; then
  image_build_inputs_path="${validation_directory}/image-build-inputs.json"
  python3 "${script_directory}/../release-candidate-dependencies/image_build_inputs.py" \
    --train "${train_path}" --catalog "${entries_path}" --output "${image_build_inputs_path}"
  candidate_build_inputs="$(jq -cS --slurpfile image "${image_build_inputs_path}" \
    '. + {image_build_inputs: $image[0]}' <<<"${candidate_build_inputs}")"
  # A rebuilt image can resolve different bytes with identical recipe inputs.
  # Bind the output namespace to this execution and keep the recipe identity
  # stable for reuse discovery and BuildKit caching.
  resolution_policy=run-bound-rebuild
  if jq -e '.candidate_image_policy.mode == "refresh"' "${train_path}" >/dev/null; then
    resolution_policy=explicit-refresh
  fi
  image_resolution="$(jq -cnS --arg policy "${resolution_policy}" --arg train_sha256 "${RELEASE_CANDIDATE_TRAIN_SHA256}" \
    --arg run_id "${GITHUB_RUN_ID:-}" --arg run_attempt "${GITHUB_RUN_ATTEMPT:-}" \
    '{schema_version:1,policy:$policy,train_sha256:$train_sha256,
      run_id:$run_id,run_attempt:$run_attempt}')"
fi

# Package builds are not bit-for-bit reproducible either: the same frozen
# inputs can produce different bytes on another execution, so a rebuild must
# never collide with an earlier execution's immutable objects. Bind every
# fresh build's output namespace to this execution, as rebuilt CI images are
# above. Reuse discovery compares build-record inputs rather than this digest,
# so it still finds compatible earlier builds. An identical retry of the same
# attempt keeps the same namespace and stays idempotent.
output_resolution='null'
if [[ "${image_resolution}" == 'null' ]]; then
  output_resolution="$(jq -cnS --arg train_sha256 "${RELEASE_CANDIDATE_TRAIN_SHA256}" \
    --arg run_id "${GITHUB_RUN_ID:-}" --arg run_attempt "${GITHUB_RUN_ATTEMPT:-}" \
    '{schema_version:1,policy:"run-bound-rebuild",train_sha256:$train_sha256,
      run_id:$run_id,run_attempt:$run_attempt}')"
fi

build_record_path="$(mktemp)"
jq -cS --argjson upstream_dependencies "${upstream_dependencies}" \
  --argjson output_resolution "${output_resolution}" \
  --argjson build_implementation_revisions "${build_implementation_revisions}" \
  --argjson build_implementation_repositories "${build_implementation_repositories}" \
  --argjson candidate_build_inputs "${candidate_build_inputs}" \
  --argjson image_resolution "${image_resolution}" \
  --arg build_datetime "${RAPIDS_DATETIME_STRING:-}" '
  {
    schema_version: 5,
    storage_layout: 2,
    producer,
    source: (.source | {artifact, repository, sha, workflow_ref, matrix}),
    build_datetime: $build_datetime,
    build_implementation_revisions: $build_implementation_revisions,
    build_implementation_repositories: $build_implementation_repositories,
    candidate_build_inputs: $candidate_build_inputs,
    upstream_dependencies: $upstream_dependencies,
    packages: [
      .entries[]
      | {
          release_catalog_key,
          package: (.package | {ecosystem, name, version, platform} + (if has("build") then {build: .build} else {} end))
        }
    ] | sort_by(.release_catalog_key, .package.ecosystem, .package.name, .package.version, .package.platform)
  } + if $image_resolution == null then {} else {image_resolution:$image_resolution} end
    + if $output_resolution == null then {} else {output_resolution:$output_resolution} end
' "${entries_path}" >"${build_record_path}"
build_input_digest="$(sha256sum "${build_record_path}" | awk '{print $1}')"
attempt_id="${GITHUB_RUN_ID:-}.${GITHUB_RUN_ATTEMPT:-}"
if [[ ! "${attempt_id}" =~ ^[0-9]+\.[0-9]+$ ]]; then
  echo "GITHUB_RUN_ID and GITHUB_RUN_ATTEMPT must be numeric for a candidate upload" >&2
  exit 1
fi
artifact_key="${RELEASE_CANDIDATE_CONTENT_PREFIX}/${repository_name}/${build_input_digest}"
build_record_key="${artifact_key}/build-record.json"
artifact_index_key="${artifact_key}/artifact-index.json"
train_bundle_key="${RELEASE_CANDIDATE_TRAIN_PREFIX}/${RELEASE_CANDIDATE_TRAIN_SHA256}/${repository_name}/${attempt_id}/${build_input_digest}"
bundle_key="${train_bundle_key}/${entries_name}"
train_key="${train_bundle_key}/bundle-reference.${RELEASE_SOURCE_ARTIFACT_NAME}.json"
# Primary package bytes and deterministic SBOMs are canonical release content.
# Generated provenance identifies a specific GitHub execution, so it remains
# under the train attempt alongside the execution catalog. A signature is kept
# there as well until its determinism contract is defined.
mapfile -t artifact_paths < <(jq -r '([.entries[] | .path, .sbom | strings] | unique) | .[]' "${entries_path}")
mapfile -t execution_paths < <(jq -r '([.entries[] | .provenance, .signature? | strings] | unique) | .[]' "${entries_path}")
head_metadata="$(mktemp)"
artifact_index_entries="$(mktemp)"
artifact_index_path="$(mktemp)"
trap 'rm -f "${head_metadata}" "${build_record_path}" "${artifact_index_entries}" "${artifact_index_path}"; rm -rf "${validation_directory}"' EXIT

upload_immutable() {
  local local_path="$1"
  local object_key="$2"
  local checksum
  checksum="$(openssl dgst -sha256 -binary "${local_path}" | base64)"

  if aws s3api head-object --bucket "${RELEASE_CANDIDATE_BUCKET}" --key "${object_key}" --checksum-mode ENABLED >"${head_metadata}" 2>/dev/null; then
    if [[ "$(jq -r '.ChecksumSHA256 // empty' "${head_metadata}")" != "${checksum}" ]]; then
      echo "existing candidate object has different bytes: ${object_key}" >&2
      exit 1
    fi
    return
  fi

  if ! aws s3api put-object --bucket "${RELEASE_CANDIDATE_BUCKET}" --key "${object_key}" --body "${local_path}" --checksum-algorithm SHA256 --checksum-sha256 "${checksum}" --if-none-match '*' >/dev/null 2>&1; then
    aws s3api head-object --bucket "${RELEASE_CANDIDATE_BUCKET}" --key "${object_key}" --checksum-mode ENABLED >"${head_metadata}"
    if [[ "$(jq -r '.ChecksumSHA256 // empty' "${head_metadata}")" != "${checksum}" ]]; then
      echo "candidate object could not be written immutably: ${object_key}" >&2
      exit 1
    fi
  fi
}

upload_artifact() {
  local relative_path="$1"
  local local_path="${bundle_root}/${relative_path}"
  upload_immutable "${local_path}" "${artifact_key}/${relative_path}"
}

upload_execution() {
  local relative_path="$1"
  local local_path="${bundle_root}/${relative_path}"
  upload_immutable "${local_path}" "${train_bundle_key}/${relative_path}"
}

for relative_path in "${artifact_paths[@]}"; do
  if ! safe_relative_path "${relative_path}" || [[ ! -f "${bundle_root}/${relative_path}" ]]; then
    echo "catalog declares a missing or unsafe candidate file: ${relative_path}" >&2
    exit 1
  fi
done
for relative_path in "${execution_paths[@]}"; do
  if ! safe_relative_path "${relative_path}" || [[ ! -f "${bundle_root}/${relative_path}" ]]; then
    echo "catalog declares a missing or unsafe candidate file: ${relative_path}" >&2
    exit 1
  fi
done

# This is the stable artifact receipt: it identifies the canonical package
# bytes without carrying GitHub run/attempt data. A retry with different bytes
# for these declared inputs must fail the immutable write rather than create a
# second implicit release candidate.
while IFS= read -r entry; do
  primary_path="$(jq -r '.path' <<<"${entry}")"
  package="$(jq -c '.package' <<<"${entry}")"
  primary_sha256="$(sha256sum "${bundle_root}/${primary_path}" | awk '{print $1}')"
  sbom_path="$(jq -r '.sbom // empty' <<<"${entry}")"
  if [[ -n "${sbom_path}" ]]; then
    sbom_sha256="$(sha256sum "${bundle_root}/${sbom_path}" | awk '{print $1}')"
  else
    sbom_sha256=""
  fi
  jq -cn \
    --arg release_catalog_key "$(jq -r '.release_catalog_key' <<<"${entry}")" \
    --arg path "${primary_path}" \
    --arg sha256 "${primary_sha256}" \
    --arg sbom_path "${sbom_path}" \
    --arg sbom_sha256 "${sbom_sha256}" \
    --argjson package "${package}" \
    '{release_catalog_key: $release_catalog_key, path: $path, sha256: $sha256, package: $package}
     + if $sbom_path == "" then {} else {sbom: {path: $sbom_path, sha256: $sbom_sha256}} end'
done < <(jq -c '.entries[]' "${entries_path}") >"${artifact_index_entries}"
jq -csS \
  --arg build_input_digest "${build_input_digest}" \
  --arg source_artifact "${RELEASE_SOURCE_ARTIFACT_NAME}" \
  '{schema_version: 3, producer: "shared-workflows", build_input_digest: $build_input_digest,
    source_artifact: $source_artifact,
    entries: sort_by(.release_catalog_key, .path)}' \
  "${artifact_index_entries}" >"${artifact_index_path}"

upload_immutable "${build_record_path}" "${build_record_key}"
for relative_path in "${artifact_paths[@]}"; do
  upload_artifact "${relative_path}"
done
# The index is the canonical artifact commit marker. Write it only after every
# byte and deterministic SBOM that it certifies is durably present. A failed
# or racing upload may leave harmless unreferenced content, but never a
# complete-looking index for a partial candidate.
upload_immutable "${artifact_index_path}" "${artifact_index_key}"
for relative_path in "${execution_paths[@]}"; do
  upload_execution "${relative_path}"
done
upload_immutable "${entries_path}" "${bundle_key}"

reference_path="$(mktemp)"
trap 'rm -f "${head_metadata}" "${build_record_path}" "${reference_path}"; rm -rf "${validation_directory}"' EXIT
jq -n \
  --arg train_sha256 "${RELEASE_CANDIDATE_TRAIN_SHA256}" \
  --arg repository "${producer_repository}" \
  --arg source_artifact "${RELEASE_SOURCE_ARTIFACT_NAME}" \
  --arg source_run_id "${GITHUB_RUN_ID}" \
  --arg source_run_attempt "${GITHUB_RUN_ATTEMPT}" \
  --arg build_input_digest "${build_input_digest}" \
  --arg artifact_key "${artifact_key}" \
  --arg build_record_key "${build_record_key}" \
  --arg artifact_index_key "${artifact_index_key}" \
  --arg bundle_key "${bundle_key}" \
  --arg package_escrow_snapshot "${escrow_snapshot}" \
  '{schema_version: 4, producer: "shared-workflows", storage_layout: 2, train_sha256: $train_sha256, repository: $repository, source_artifact: $source_artifact, source_run_id: $source_run_id, source_run_attempt: $source_run_attempt, build_input_digest: $build_input_digest, artifact_key: $artifact_key, build_record_key: $build_record_key, artifact_index_key: $artifact_index_key, bundle_key: $bundle_key}
   + if $package_escrow_snapshot == "" then {} else {package_escrow_snapshot: $package_escrow_snapshot} end' \
  >"${reference_path}"

upload_reference() {
  local checksum
  checksum="$(openssl dgst -sha256 -binary "${reference_path}" | base64)"
  if aws s3api head-object --bucket "${RELEASE_CANDIDATE_BUCKET}" --key "${train_key}" --checksum-mode ENABLED >"${head_metadata}" 2>/dev/null; then
    if [[ "$(jq -r '.ChecksumSHA256 // empty' "${head_metadata}")" != "${checksum}" ]]; then
      echo "existing train reference has different bytes: ${train_key}" >&2
      exit 1
    fi
    return
  fi
  if ! aws s3api put-object --bucket "${RELEASE_CANDIDATE_BUCKET}" --key "${train_key}" --body "${reference_path}" --checksum-algorithm SHA256 --checksum-sha256 "${checksum}" --if-none-match '*' >/dev/null 2>&1; then
    aws s3api head-object --bucket "${RELEASE_CANDIDATE_BUCKET}" --key "${train_key}" --checksum-mode ENABLED >"${head_metadata}"
    if [[ "$(jq -r '.ChecksumSHA256 // empty' "${head_metadata}")" != "${checksum}" ]]; then
      echo "candidate train reference could not be written immutably: ${train_key}" >&2
      exit 1
    fi
  fi
}

upload_reference

# Discovery pointers are append-only hints, written only after all referenced
# content and execution evidence are committed. Readers still verify the prior
# train, execution and every authoritative object before adopting the result.
if [[ -n "${image_build_inputs_path}" ]]; then
  image_inputs_sha256="$(jq -cSj . "${image_build_inputs_path}" | sha256sum | awk '{print $1}')"
  image_reuse_index="${validation_directory}/image-reuse-index.json"
  jq -cnS \
    --slurpfile image "${image_build_inputs_path}" \
    --slurpfile reference "${reference_path}" \
    --arg descriptor_sha256 "${image_inputs_sha256}" \
    --arg record_sha256 "${build_input_digest}" \
    --arg index_sha256 "$(sha256sum "${artifact_index_path}" | awk '{print $1}')" \
    --arg catalog_sha256 "$(sha256sum "${entries_path}" | awk '{print $1}')" \
    '{schema_version: 1, image_build_inputs_sha256: $descriptor_sha256,
      image_build_inputs: $image[0], reference: $reference[0],
      build_record_sha256: $record_sha256, artifact_index_sha256: $index_sha256,
      catalog_sha256: $catalog_sha256}' >"${image_reuse_index}"
  upload_immutable "${image_reuse_index}" \
    "${RELEASE_CANDIDATE_CONTENT_PREFIX}/${repository_name}/reuse-index/${image_inputs_sha256}/${build_input_digest}/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}.json"
fi

# File the row under the reuse key dependency setup computed for it, so a later
# run can find this exact artifact for a row with the same inputs. The pointer
# carries the key's own record and the digests a reuse check re-verifies; it is
# a hint, never authority. Rows without a key (no digest-pinned image) are not
# indexed.
if [[ -n "${row_reuse_key}" ]]; then
  row_reuse_index="${validation_directory}/row-reuse-index.json"
  jq -cnS \
    --slurpfile key_record "${row_reuse_key_file}" \
    --slurpfile reference "${reference_path}" \
    --arg row_reuse_key "${row_reuse_key}" \
    --arg record_sha256 "${build_input_digest}" \
    --arg index_sha256 "$(sha256sum "${artifact_index_path}" | awk '{print $1}')" \
    --arg catalog_sha256 "$(sha256sum "${entries_path}" | awk '{print $1}')" \
    --argjson same_run_inputs "${same_run_inputs_json}" \
    '{schema_version: 1, row_reuse_key: $row_reuse_key, key_record: $key_record[0], reference: $reference[0],
      build_record_sha256: $record_sha256, artifact_index_sha256: $index_sha256, catalog_sha256: $catalog_sha256,
      same_run_inputs: $same_run_inputs}' \
    >"${row_reuse_index}"
  upload_immutable "${row_reuse_index}" \
    "${RELEASE_CANDIDATE_CONTENT_PREFIX}/${repository_name}/row-reuse-index/${row_reuse_key}/${RELEASE_SOURCE_ARTIFACT_NAME}/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}.json"
  # Also file the key record under the row itself (what names it, not what it was
  # built from), so the reuse plan can say which input changed when a later run
  # of the row misses: the index above is looked up by the whole key and can't.
  # reuse_plan.py's ROW_DIGEST_JQ is this exact filter.
  row_digest="$(jq -cSj '{producer: .producer.repository, row: .row, entrypoint: .build.entrypoint}' \
    "${row_reuse_key_file}" | sha256sum | awk '{print $1}')"
  row_reuse_history="${validation_directory}/row-reuse-history.json"
  jq -cnS \
    --slurpfile key_record "${row_reuse_key_file}" \
    --arg row_reuse_key "${row_reuse_key}" \
    --arg train_sha256 "${RELEASE_CANDIDATE_TRAIN_SHA256}" \
    --arg run_id "${GITHUB_RUN_ID}" \
    --arg run_attempt "${GITHUB_RUN_ATTEMPT}" \
    '{schema_version: 1, row_reuse_key: $row_reuse_key, key_record: $key_record[0], train_sha256: $train_sha256,
      run_id: $run_id, run_attempt: $run_attempt}' \
    >"${row_reuse_history}"
  upload_immutable "${row_reuse_history}" \
    "${RELEASE_CANDIDATE_CONTENT_PREFIX}/${repository_name}/row-reuse-history/${row_digest}/${RELEASE_SOURCE_ARTIFACT_NAME}/${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}.json"
else
  echo "No row reuse key for ${RELEASE_SOURCE_ARTIFACT_NAME}; it is not indexed for reuse."
fi

# Log the references rather than writing a step summary: a release run has one
# upload per matrix row, and a summary block for each floods the run page.
printf 'Reusable candidate artifacts: s3://%s/%s\n' "${RELEASE_CANDIDATE_BUCKET}" "${artifact_key}"
printf 'Candidate train reference: s3://%s/%s\n' "${RELEASE_CANDIDATE_BUCKET}" "${train_key}"
