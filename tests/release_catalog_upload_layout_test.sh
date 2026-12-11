#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

# Exercise the immutable candidate-store split without AWS credentials. The
# fake CLI deliberately implements only the S3 calls made by upload-s3.sh.
set -euo pipefail

repository_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
temporary_directory="$(mktemp -d)"
trap 'rm -rf "${temporary_directory}"' EXIT
mkdir -p "${temporary_directory}/bin" "${temporary_directory}/bundle/release-evidence"

cat >"${temporary_directory}/bin/aws" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

if [[ "$1" == "s3" && "$2" == "cp" && "$3" == "--no-progress" ]]; then
  source="$4"
  destination="$5"
  bucket_key="${source#s3://}"
  bucket="${bucket_key%%/*}"
  key="${bucket_key#*/}"
  cp "${FAKE_S3}/${bucket}/${key}" "${destination}"
  exit 0
fi
[[ "$1" == "s3api" ]]
operation="$2"
shift 2
bucket=""
key=""
body=""
conditional=""
while [[ "$#" -gt 0 ]]; do
  case "$1" in
    --bucket) bucket="$2"; shift 2 ;;
    --key) key="$2"; shift 2 ;;
    --body) body="$2"; shift 2 ;;
    --if-none-match) conditional="$2"; shift 2 ;;
    --tagging)
      echo "AccessDenied: producers cannot set retention tags, including during creation" >&2
      exit 1
      ;;
    *) shift ;;
  esac
done
path="${FAKE_S3}/${bucket}/${key}"
case "${operation}" in
  head-object)
    [[ -f "${path}" ]]
    checksum="$(openssl dgst -sha256 -binary "${path}" | base64)"
    printf '{"ChecksumSHA256":"%s"}\n' "${checksum}"
    ;;
  put-object)
    [[ "${conditional}" == '*' ]]
    [[ ! -e "${path}" ]]
    mkdir -p "$(dirname "${path}")"
    cp "${body}" "${path}"
    printf '%s\n' "${key}" >>"${FAKE_LOG}"
    ;;
  *)
    echo "unsupported fake AWS operation: ${operation}" >&2
    exit 2
    ;;
esac
EOF
chmod +x "${temporary_directory}/bin/aws"

cat >"${temporary_directory}/bundle/release-catalog-entries.conda.json" <<'EOF'
{
  "schema_version": 1,
  "producer": "shared-workflows",
  "source": {
    "artifact": "conda",
    "repository": "rapidsai/example",
    "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "workflow_ref": "rapidsai/example/.github/workflows/build.yaml@refs/heads/main",
    "run_id": "101",
    "run_attempt": "1",
    "matrix": {"arch": "x86_64", "cuda_version": "12.0", "python_version": "3.12"}
  },
  "entries": [{
    "release_catalog_key": "conda:example",
    "path": "linux-64/example-26.10.00.conda",
    "sbom": "release-evidence/example.spdx.json",
    "provenance": "release-evidence/example.intoto.jsonl",
    "package": {"ecosystem": "conda", "name": "example", "version": "26.10.00", "platform": "linux-64"}
  }]
}
EOF
mkdir -p "${temporary_directory}/bundle/linux-64"
printf 'package bytes\n' >"${temporary_directory}/bundle/linux-64/example-26.10.00.conda"
printf '{"spdxVersion":"SPDX-2.3"}\n' >"${temporary_directory}/bundle/release-evidence/example.spdx.json"
printf '{"run":"101"}\n' >"${temporary_directory}/bundle/release-evidence/example.intoto.jsonl"
printf '{"schema_version":1,"dependencies":[]}\n' >"${temporary_directory}/upstream-inputs.json"
implementation_repositories='{"gha-tools":"rapidsai/gha-tools","shared-actions":"rapidsai/shared-actions","shared-workflows":"rapidsai/shared-workflows"}'
cat >"${temporary_directory}/release-train.json" <<'EOF'
{
  "release_version": "26.10",
  "version_contract": {"source_tag": "v26.10.00", "package_versions": {"conda": "26.10.00"}},
  "release_units": [
    {"id":"conda:example","artifact_family":"conda","dependencies":["source:foo"]},
    {"id":"source:foo","artifact_family":"source","repository":"foo","source_revision":"ffffffffffffffffffffffffffffffffffffffff"}
  ],
  "source_revisions": {"foo":"ffffffffffffffffffffffffffffffffffffffff"},
  "github_repositories": {"foo":"rapidsai/foo"},
  "build_tool_revisions": {
    "dependency-file-generator":"1111111111111111111111111111111111111111",
    "rapids-build-backend":"2222222222222222222222222222222222222222",
    "rapids-cmake":"3333333333333333333333333333333333333333"
  }
}
EOF
train_sha256="$(jq -cSj 'del(.train_sha256)' "${temporary_directory}/release-train.json" | sha256sum | awk '{print $1}')"
mkdir -p "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}"
cp "${temporary_directory}/release-train.json" \
  "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/release-train.json"
bash "${repository_root}/release-candidate-dependencies/write-source-inputs.sh" \
  --train "${temporary_directory}/release-train.json" \
  --output "${temporary_directory}/source-inputs.json" \
  --target-unit conda:example
# The versions dependency setup writes into a row's build inputs, from the train.
train_versions() {
  python3 "${repository_root}/release-candidate-dependencies/row_key_inputs.py" versions \
    --train "${temporary_directory}/release-train.json"
}
jq -cnS \
  --argjson source_inputs "$(cat "${temporary_directory}/source-inputs.json")" \
  --argjson versions "$(train_versions)" \
  '{schema_version:1,train_inputs:{lock_receipt_sha256:"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",variant_receipt_sha256:"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},build_policy:{sccache:true},build_implementation_repositories:{"gha-tools":"rapidsai/gha-tools","shared-actions":"rapidsai/shared-actions","shared-workflows":"rapidsai/shared-workflows"},source_inputs:$source_inputs,versions:$versions}' \
  >"${temporary_directory}/candidate-build-inputs.json"

run_upload() {
  local implementation_revisions="$2"
  local repositories="${7:-${implementation_repositories}}"
  jq -cS --argjson repositories "${repositories}" \
    '. + {build_implementation_repositories: $repositories}' \
    "${temporary_directory}/candidate-build-inputs.json" \
    >"${temporary_directory}/candidate-build-inputs.normalized.json"
  mv "${temporary_directory}/candidate-build-inputs.normalized.json" \
    "${temporary_directory}/candidate-build-inputs.json"
  local gha_tools_revision
  local shared_actions_revision
  local build_datetime
  gha_tools_revision="$(jq -r '."gha-tools"' <<<"${implementation_revisions}")"
  shared_actions_revision="$(jq -r '."shared-actions"' <<<"${implementation_revisions}")"
  gha_tools_revision="${3:-${gha_tools_revision}}"
  shared_actions_revision="${4:-${shared_actions_revision}}"
  build_datetime="${5-260901120000}"
  GITHUB_RUN_ATTEMPT="$1" \
    PATH="${temporary_directory}/bin:${PATH}" \
    FAKE_S3="${temporary_directory}/s3" \
    FAKE_LOG="${temporary_directory}/put-objects.log" \
    RELEASE_ARTIFACT_DIRECTORY="${temporary_directory}/bundle" \
    RELEASE_CANDIDATE_BUCKET="candidate-store" \
    RELEASE_CANDIDATE_CONTENT_PREFIX="artifacts" \
    RELEASE_CANDIDATE_TRAIN_PREFIX="train-state" \
    RELEASE_CANDIDATE_TRAIN_SHA256="${train_sha256}" \
    RELEASE_SOURCE_ARTIFACT_NAME="${9:-conda}" \
    GITHUB_REPOSITORY="${8:-rapidsai/example}" \
    GITHUB_RUN_ID="${10:-101}" \
    GITHUB_STEP_SUMMARY="${temporary_directory}/summary" \
    RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REVISIONS="${implementation_revisions}" \
    RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REPOSITORIES="${repositories}" \
    RELEASE_CANDIDATE_GHA_TOOLS_REVISION="${gha_tools_revision}" \
    RELEASE_CANDIDATE_CATALOG_SHARED_ACTIONS_REPOSITORY="${6:-rapidsai/shared-actions}" \
    RELEASE_CANDIDATE_CATALOG_SHARED_ACTIONS_REVISION="${shared_actions_revision}" \
    RELEASE_CANDIDATE_UPSTREAM_INPUTS="${temporary_directory}/upstream-inputs.json" \
    RELEASE_CANDIDATE_BUILD_INPUTS="${temporary_directory}/candidate-build-inputs.json" \
    RELEASE_CANDIDATE_SOURCE_INPUTS="${temporary_directory}/source-inputs.json" \
    RAPIDS_DATETIME_STRING="${build_datetime}" \
    "${repository_root}/release-catalog/upload-candidate-s3.sh"
}

base_implementation_revisions='{"gha-tools":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","shared-actions":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","shared-workflows":"cccccccccccccccccccccccccccccccccccccccc"}'
changed_implementation_revisions='{"gha-tools":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","shared-actions":"dddddddddddddddddddddddddddddddddddddddd","shared-workflows":"cccccccccccccccccccccccccccccccccccccccc"}'

run_upload 1 "${base_implementation_revisions}" >"${temporary_directory}/upload.log"
initial_created="$(wc -l <"${temporary_directory}/put-objects.log")"
run_upload 1 "${base_implementation_revisions}"
[[ "$(wc -l <"${temporary_directory}/put-objects.log")" == "${initial_created}" ]]
artifact_root="${temporary_directory}/s3/candidate-store/artifacts/example"
artifact_digest="$(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \;)"
canonical="${artifact_root}/${artifact_digest}"
train="${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/example"
test -f "${canonical}/artifact-index.json"
test -f "${canonical}/linux-64/example-26.10.00.conda"
test -f "${train}/101.1/${artifact_digest}/release-catalog-entries.conda.json"
test -f "${train}/101.1/${artifact_digest}/release-evidence/example.intoto.jsonl"
test ! -d "${artifact_root}/${artifact_digest}/attempts"
# One summary block per matrix row floods a release run's page, so the
# references go to the job log; a run-level summary can tabulate them.
if [[ -s "${temporary_directory}/summary" ]]; then
  echo "candidate upload wrote a per-job step summary" >&2
  exit 1
fi
grep -qF "Reusable candidate artifacts: s3://candidate-store/artifacts/example/${artifact_digest}" "${temporary_directory}/upload.log"
grep -qF "Candidate train reference: s3://candidate-store/train-state/${train_sha256}/example/101.1/${artifact_digest}/bundle-reference.conda.json" "${temporary_directory}/upload.log"
jq -e '.upstream_dependencies == []' "${canonical}/build-record.json" >/dev/null
jq -e '.schema_version == 5 and .storage_layout == 2 and .build_datetime == "260901120000"' "${canonical}/build-record.json" >/dev/null
jq -e '.candidate_build_inputs.build_implementation_repositories == {"gha-tools":"rapidsai/gha-tools","shared-actions":"rapidsai/shared-actions","shared-workflows":"rapidsai/shared-workflows"}' "${canonical}/build-record.json" >/dev/null
jq -e '.candidate_build_inputs.source_inputs.sources.foo == {"repository":"rapidsai/foo","revision":"ffffffffffffffffffffffffffffffffffffffff"} and (.candidate_build_inputs.source_inputs.build_tools | length) == 3' "${canonical}/build-record.json" >/dev/null
jq -e '.schema_version == 3 and .source_artifact == "conda"' "${canonical}/artifact-index.json" >/dev/null
artifact_line="$(grep -nF "${artifact_digest}/linux-64/example-26.10.00.conda" "${temporary_directory}/put-objects.log" | cut -d: -f1)"
index_line="$(grep -nF "${artifact_digest}/artifact-index.json" "${temporary_directory}/put-objects.log" | cut -d: -f1)"
if [[ -z "${artifact_line}" || -z "${index_line}" || "${index_line}" -le "${artifact_line}" ]]; then
  echo "canonical artifact index was not committed after its artifact bytes" >&2
  exit 1
fi
jq -e '.build_implementation_revisions == {"gha-tools":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","shared-actions":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","shared-workflows":"cccccccccccccccccccccccccccccccccccccccc"}' "${canonical}/build-record.json" >/dev/null
if jq -e 'tostring | test("run_id|run_attempt")' "${canonical}/artifact-index.json" >/dev/null; then
  echo "canonical artifact index contains GitHub execution metadata" >&2
  exit 1
fi
jq -e '.source_run_id == "101" and .source_run_attempt == "1"' \
  "${train}/101.1/${artifact_digest}/bundle-reference.conda.json" >/dev/null

# A train-generated run uploads for the producer it builds, not for the
# repository that runs the job: every key must carry the producer's name.
# It runs on a copy of the fixture so the executions counted below are unchanged.
# Bash scoping is dynamic, so run_upload sees the local temporary_directory below.
producer_upload_case() {
  local isolated="${temporary_directory}.producer"
  rm -rf "${isolated}"
  cp -R "${temporary_directory}" "${isolated}"
  local temporary_directory="${isolated}"
  local train="${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/example"
  RELEASE_CANDIDATE_PRODUCER_REPOSITORY="rapidsai/example" \
    run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" "" "" "rapidsai/release-tracking" conda 777
  test -d "${train}/777.1"
  test ! -e "${temporary_directory}/s3/candidate-store/artifacts/release-tracking"
  test ! -e "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/release-tracking"
  jq -e '.source_run_id == "777"' "$(find "${train}/777.1" -name 'bundle-reference.conda.json' -print -quit)" >/dev/null
  if RELEASE_CANDIDATE_PRODUCER_REPOSITORY="example" \
    run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" "" "" "rapidsai/release-tracking" conda 778 >/dev/null 2>"${temporary_directory}/producer.error"; then
    echo "uploader accepted a producer repository without an owner" >&2
    exit 1
  fi
  grep -Fx 'GITHUB_REPOSITORY must use owner/repository format' "${temporary_directory}/producer.error"
  test ! -d "${train}/778.1"
  rm -rf "${isolated}"
}
producer_upload_case
legacy_build_input_digest="$(jq -r '.build_input_digest' \
  "${train}/101.1/${artifact_digest}/bundle-reference.conda.json")"
cp "${temporary_directory}/candidate-build-inputs.json" \
  "${temporary_directory}/candidate-build-inputs.legacy.json"
jq '. + {ci_image_preflight:{preflight_sha256:("f" * 64),build_input_extension:{schema_version:1,train_sha256:("a" * 64),request_sha256:("b" * 64),consumption_receipt_sha256:("c" * 64),consumer_id:"example-test",release_unit_id:"conda:example",source_sha:("d" * 40),images:[],sha256:("e" * 64)},runtime_image:{identity:{ecosystem:"container",name:"registry.example/ci",version:"26.12",build:"26.12-cuda12.9.2-rockylinux8-py3.12-amd64",platform:"linux/amd64"},reference:("registry.example/ci@sha256:" + ("d" * 64)),runnable_manifest_sha256:("d" * 64)}}}' \
  "${temporary_directory}/candidate-build-inputs.legacy.json" \
  >"${temporary_directory}/candidate-build-inputs.with-image.json"
mv "${temporary_directory}/candidate-build-inputs.with-image.json" \
  "${temporary_directory}/candidate-build-inputs.json"
run_upload 3 "${base_implementation_revisions}"
image_reference_path="$(find "${train}/101.3" -name 'bundle-reference.conda.json' -print -quit)"
image_artifact_digest="$(jq -r '.artifact_key | split("/")[-1]' "${image_reference_path}")"
image_build_input_digest="$(jq -r '.build_input_digest' \
  "${image_reference_path}")"
if [[ "${image_build_input_digest}" == "${legacy_build_input_digest}" ]]; then
  echo "candidate image preflight did not change the BuildInput digest" >&2
  exit 1
fi
jq -e '.candidate_build_inputs.ci_image_preflight.runtime_image.reference == "registry.example/ci@sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"' \
  "${artifact_root}/${image_artifact_digest}/build-record.json" >/dev/null
# Keep the existing count-based uploader fixtures independent from this
# one-off BuildInput-digest assertion.
rm -rf "${artifact_root:?}/${image_artifact_digest}" "${train:?}/101.3"
cp "${temporary_directory}/candidate-build-inputs.legacy.json" \
  "${temporary_directory}/candidate-build-inputs.json"
cp "${temporary_directory}/source-inputs.json" "${temporary_directory}/source-inputs.valid.json"
jq '.sources.foo.revision = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"' \
  "${temporary_directory}/source-inputs.valid.json" >"${temporary_directory}/source-inputs.json"
if run_upload 6 "${base_implementation_revisions}" >/dev/null 2>&1; then
  echo "upload accepted source inputs that differ from the frozen train" >&2
  exit 1
fi
mv "${temporary_directory}/source-inputs.valid.json" "${temporary_directory}/source-inputs.json"
if run_upload 9 "${base_implementation_revisions}" "dddddddddddddddddddddddddddddddddddddddd" >/dev/null 2>&1; then
  echo "upload accepted a gha-tools revision that does not match the release train" >&2
  exit 1
fi
if run_upload 9 "${base_implementation_revisions}" "" "dddddddddddddddddddddddddddddddddddddddd" >/dev/null 2>&1; then
  echo "upload accepted a shared-actions revision that does not match the release train" >&2
  exit 1
fi

run_upload 2 "${changed_implementation_revisions}"
test -n "$(find "${train}/101.2" -name 'bundle-reference.conda.json' -print -quit)"
mapfile -t artifact_digests < <(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
if [[ "${#artifact_digests[@]}" -ne 2 || "${artifact_digests[0]}" == "${artifact_digests[1]}" ]]; then
  echo "shared build implementation change did not create a distinct build-input digest" >&2
  exit 1
fi
cat >"${temporary_directory}/upstream-inputs.json" <<'EOF'
{
  "schema_version": 1,
  "dependencies": [{
    "artifact_key": "artifacts/rapids-logger/input",
    "path": "noarch/rapids-logger-0.3.0.conda",
    "release_catalog_key": "conda:rapids-logger",
    "producer": {
      "repository": "rapidsai/rapids-logger",
      "sha": "cccccccccccccccccccccccccccccccccccccccc",
      "build_input_digest": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
    },
    "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "package": {"ecosystem": "conda", "name": "rapids-logger", "version": "0.3.0", "platform": "noarch"}
  }]
}
EOF
run_upload 3 "${base_implementation_revisions}"
mapfile -t artifact_digests < <(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
if [[ "${#artifact_digests[@]}" -ne 3 ]]; then
  echo "upstream input change did not create a distinct build-input digest" >&2
  exit 1
fi
test -n "$(find "${train}/101.3" -name 'bundle-reference.conda.json' -print -quit)"
upstream_digest=""
for candidate_digest in "${artifact_digests[@]}"; do
  candidate_record="${artifact_root}/${candidate_digest}/build-record.json"
  if jq -e '.upstream_dependencies | length == 1' "${candidate_record}" >/dev/null; then
    upstream_digest="${candidate_digest}"
    break
  fi
done
if [[ -z "${upstream_digest}" ]]; then
  echo "unable to find the canonical artifact record with the upstream dependency" >&2
  exit 1
fi
jq -e '
  .upstream_dependencies == [{
    artifact_key: "artifacts/rapids-logger/input",
    path: "noarch/rapids-logger-0.3.0.conda",
    release_catalog_key: "conda:rapids-logger",
    producer: {
      repository: "rapidsai/rapids-logger",
      sha: "cccccccccccccccccccccccccccccccccccccccc",
      build_input_digest: "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
    },
    sha256: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    package: {
      ecosystem: "conda", name: "rapids-logger", version: "0.3.0", platform: "noarch"
    }
  }]
' "${artifact_root}/${upstream_digest}/build-record.json" >/dev/null
run_upload 4 "${base_implementation_revisions}" "" "" "260901120001"
mapfile -t artifact_digests < <(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
if [[ "${#artifact_digests[@]}" -ne 4 ]]; then
  echo "build timestamp change did not create a distinct build-input digest" >&2
  exit 1
fi
run_upload 5 "${base_implementation_revisions}" "" "" ""
mapfile -t artifact_digests < <(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
if [[ "${#artifact_digests[@]}" -ne 5 ]]; then
  echo "empty build timestamp was not accepted as a stable build input" >&2
  exit 1
fi
jq -cnS --argjson source_inputs "$(cat "${temporary_directory}/source-inputs.json")" --argjson versions "$(train_versions)" '{schema_version:1,train_inputs:{lock_receipt_sha256:"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",variant_receipt_sha256:"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},build_policy:{sccache:true},source_inputs:$source_inputs,versions:$versions}' >"${temporary_directory}/candidate-build-inputs.json"
run_upload 7 "${base_implementation_revisions}"
mapfile -t artifact_digests < <(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
if [[ "${#artifact_digests[@]}" -ne 6 ]]; then
  echo "train lock receipt change did not create a distinct build-input digest" >&2
  exit 1
fi
jq -cnS --argjson source_inputs "$(cat "${temporary_directory}/source-inputs.json")" --argjson versions "$(train_versions)" '{schema_version:1,train_inputs:{lock_receipt_sha256:"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",variant_receipt_sha256:"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"},build_policy:{sccache:true},source_inputs:$source_inputs,versions:$versions}' >"${temporary_directory}/candidate-build-inputs.json"
run_upload 8 "${base_implementation_revisions}"
mapfile -t artifact_digests < <(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
if [[ "${#artifact_digests[@]}" -ne 7 ]]; then
  echo "train variant receipt change did not create a distinct build-input digest" >&2
  exit 1
fi
jq -cnS --argjson source_inputs "$(cat "${temporary_directory}/source-inputs.json")" --argjson versions "$(train_versions)" '{schema_version:1,train_inputs:{lock_receipt_sha256:"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",variant_receipt_sha256:"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},build_policy:{sccache:false},source_inputs:$source_inputs,versions:$versions}' >"${temporary_directory}/candidate-build-inputs.json"
run_upload 9 "${base_implementation_revisions}"
mapfile -t artifact_digests < <(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
if [[ "${#artifact_digests[@]}" -ne 8 ]]; then
  echo "sccache policy change did not create a distinct build-input digest" >&2
  exit 1
fi
fork_implementation_repositories='{"gha-tools":"rapidsai/gha-tools","shared-actions":"msarahan/shared-actions","shared-workflows":"rapidsai/shared-workflows"}'
run_upload 10 "${base_implementation_revisions}" "" "" "260901120000" "msarahan/shared-actions" "${fork_implementation_repositories}"
mapfile -t artifact_digests < <(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
if [[ "${#artifact_digests[@]}" -ne 9 ]]; then
  echo "implementation repository mapping change did not create a distinct build-input digest" >&2
  exit 1
fi
fork_record="$(find "${artifact_root}" -name build-record.json -exec grep -l 'msarahan/shared-actions' {} \; | head -n 1)"
jq -e '.build_implementation_repositories."shared-actions" == "msarahan/shared-actions"' "${fork_record}" >/dev/null
jq '.source_revisions.foo = "9999999999999999999999999999999999999999" | .release_units[1].source_revision = "9999999999999999999999999999999999999999"' \
  "${temporary_directory}/release-train.json" >"${temporary_directory}/release-train.changed.json"
mv "${temporary_directory}/release-train.changed.json" "${temporary_directory}/release-train.json"
train_sha256="$(jq -cSj 'del(.train_sha256)' "${temporary_directory}/release-train.json" | sha256sum | awk '{print $1}')"
mkdir -p "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}"
cp "${temporary_directory}/release-train.json" \
  "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/release-train.json"
bash "${repository_root}/release-candidate-dependencies/write-source-inputs.sh" \
  --train "${temporary_directory}/release-train.json" \
  --output "${temporary_directory}/source-inputs.json" \
  --target-unit conda:example
jq -cS --argjson source_inputs "$(cat "${temporary_directory}/source-inputs.json")" \
  '.source_inputs = $source_inputs' "${temporary_directory}/candidate-build-inputs.json" \
  >"${temporary_directory}/candidate-build-inputs.changed.json"
mv "${temporary_directory}/candidate-build-inputs.changed.json" \
  "${temporary_directory}/candidate-build-inputs.json"
run_upload 11 "${base_implementation_revisions}"
mapfile -t artifact_digests < <(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
if [[ "${#artifact_digests[@]}" -ne 10 ]]; then
  echo "source-only dependency revision change did not create a distinct build-input digest" >&2
  exit 1
fi
# The build record holds the versions the row was stamped with, so reuse
# discovery compares them.
version_record="$(find "${artifact_root}" -name build-record.json -newer "${temporary_directory}/release-train.json" -print -quit)"
jq -e --argjson versions "$(train_versions)" '.candidate_build_inputs.versions == $versions' "${version_record}" >/dev/null
# Build inputs without the train's versions, or with other versions, are rejected
# before anything is written.
command cp -f "${temporary_directory}/candidate-build-inputs.json" "${temporary_directory}/candidate-build-inputs.valid.json"
for bad_versions in 'del(.versions)' '.versions.package_versions.conda = "26.10.01"' '.versions.release_version = "26.12"'; do
  jq -cS "${bad_versions}" "${temporary_directory}/candidate-build-inputs.valid.json" \
    >|"${temporary_directory}/candidate-build-inputs.json"
  before_versions="$(wc -l <"${temporary_directory}/put-objects.log")"
  if run_upload 11 "${base_implementation_revisions}" >/dev/null 2>"${temporary_directory}/versions.error"; then
    echo "upload accepted build inputs whose versions are not the train's (${bad_versions})" >&2
    exit 1
  fi
  grep -qF "RELEASE_CANDIDATE_BUILD_INPUTS is invalid" "${temporary_directory}/versions.error"
  [[ "$(wc -l <"${temporary_directory}/put-objects.log")" == "${before_versions}" ]]
done
command cp -f "${temporary_directory}/candidate-build-inputs.valid.json" "${temporary_directory}/candidate-build-inputs.json"
# A train that changes only versions (alpha to final on the same commits) gives
# a distinct build-input digest, so its packages are never the old version's.
jq '.version_contract.package_versions.conda = "26.10.01"' \
  "${temporary_directory}/release-train.json" >"${temporary_directory}/release-train.changed.json"
mv "${temporary_directory}/release-train.changed.json" "${temporary_directory}/release-train.json"
train_sha256="$(jq -cSj 'del(.train_sha256)' "${temporary_directory}/release-train.json" | sha256sum | awk '{print $1}')"
mkdir -p "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}"
cp "${temporary_directory}/release-train.json" \
  "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/release-train.json"
jq -cS --argjson versions "$(train_versions)" '.versions = $versions' \
  "${temporary_directory}/candidate-build-inputs.json" >|"${temporary_directory}/candidate-build-inputs.changed.json"
mv "${temporary_directory}/candidate-build-inputs.changed.json" "${temporary_directory}/candidate-build-inputs.json"
run_upload 11 "${base_implementation_revisions}"
mapfile -t artifact_digests < <(find "${artifact_root}" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; | sort)
if [[ "${#artifact_digests[@]}" -ne 11 ]]; then
  echo "version-only train change did not create a distinct build-input digest" >&2
  exit 1
fi

# ----- package escrow -----------------------------------------------------------
# A row's train reference records the escrow snapshot the row read, and only a
# row that read exactly the snapshot its train names may upload: a row that
# bypassed the escrow, or read another snapshot, fails before anything is written.
jq -e 'has("package_escrow_snapshot") | not' "${train}/101.1/${artifact_digest}/bundle-reference.conda.json" >/dev/null
escrow_snapshot="$(printf 'e%.0s' $(seq 64))"
other_snapshot="$(printf 'f%.0s' $(seq 64))"
use_train() {
  jq -S "$1" "${temporary_directory}/release-train.base.json" >|"${temporary_directory}/release-train.json"
  train_sha256="$(jq -cSj 'del(.train_sha256)' "${temporary_directory}/release-train.json" | sha256sum | awk '{print $1}')"
  mkdir -p "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}"
  command cp -f "${temporary_directory}/release-train.json" \
    "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/release-train.json"
}
command cp -f "${temporary_directory}/release-train.json" "${temporary_directory}/release-train.base.json"
escrow_train=".package_escrow = {bucket: \"rapids-release-package-escrow\", region: \"us-east-2\", snapshot: \"${escrow_snapshot}\", channels: \"conda-forge\"}"

use_train "${escrow_train}"
PACKAGE_ESCROW_SNAPSHOT="${escrow_snapshot}" run_upload 21 "${base_implementation_revisions}" >/dev/null
escrow_reference="$(find "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/example/101.21" -name 'bundle-reference.conda.json' -print -quit)"
jq -e --arg snapshot "${escrow_snapshot}" '.package_escrow_snapshot == $snapshot' "${escrow_reference}" >/dev/null

for escrow_case in "${escrow_train}|" "${escrow_train}|${other_snapshot}" ".|${escrow_snapshot}" "${escrow_train}|not-a-snapshot"; do
  use_train "${escrow_case%%|*}"
  before_escrow="$(wc -l <"${temporary_directory}/put-objects.log")"
  if PACKAGE_ESCROW_SNAPSHOT="${escrow_case#*|}" run_upload 22 "${base_implementation_revisions}" \
    >/dev/null 2>"${temporary_directory}/escrow.error"; then
    echo "upload accepted a row whose escrow snapshot is not its train's (${escrow_case})" >&2
    exit 1
  fi
  grep -qF "package escrow" "${temporary_directory}/escrow.error"
  [[ "$(wc -l <"${temporary_directory}/put-objects.log")" == "${before_escrow}" ]]
done
use_train "."

# The legacy uploader must also work with a producer identity that cannot tag
# newly created objects. Its identical retry must not rewrite any bytes.
cp "${temporary_directory}/bundle/release-catalog-entries.conda.json" \
  "${temporary_directory}/bundle/release-catalog-entries.json"
run_legacy_upload() {
  PATH="${temporary_directory}/bin:${PATH}" \
    FAKE_S3="${temporary_directory}/s3" \
    FAKE_LOG="${temporary_directory}/legacy-put-objects.log" \
    RELEASE_ARTIFACT_DIRECTORY="${temporary_directory}/bundle" \
    RELEASE_CANDIDATE_BUCKET="candidate-store" \
    RELEASE_CANDIDATE_PREFIX="legacy" \
    RELEASE_CANDIDATE_TRAIN_SHA256="${train_sha256}" \
    RELEASE_SOURCE_ARTIFACT_NAME="conda" \
    GITHUB_REPOSITORY="rapidsai/example" \
    GITHUB_RUN_ID=101 \
    GITHUB_STEP_SUMMARY="${temporary_directory}/summary" \
    "${repository_root}/release-catalog/upload-s3.sh"
}
run_legacy_upload >"${temporary_directory}/legacy-upload.log"
legacy_created="$(wc -l <"${temporary_directory}/legacy-put-objects.log")"
if [[ -s "${temporary_directory}/summary" ]]; then
  echo "release catalog upload wrote a per-job step summary" >&2
  exit 1
fi
grep -qF "Release catalog companion: s3://candidate-store/legacy/" "${temporary_directory}/legacy-upload.log"
run_legacy_upload
[[ "$(wc -l <"${temporary_directory}/legacy-put-objects.log")" == "${legacy_created}" ]]
printf 'different bytes\n' >"${temporary_directory}/bundle/linux-64/example-26.10.00.conda"
if run_legacy_upload >/dev/null 2>&1; then
  echo "legacy upload accepted changed existing bytes" >&2
  exit 1
fi
# Builds are not bit-for-bit reproducible. A new execution with identical
# frozen inputs and different bytes gets its own execution-bound namespace
# instead of colliding with the earlier execution's immutable objects.
execution_digest() {
  local current_train="${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/example"
  jq -r '.build_input_digest' "$(find "${current_train}/101.$1" -name 'bundle-reference.conda.json' -print -quit)"
}
cp "${temporary_directory}/bundle/linux-64/example-26.10.00.conda" "${temporary_directory}/first-execution.conda"
run_upload 12 "${base_implementation_revisions}"
first_execution="$(execution_digest 12)"
jq -e --arg train_sha256 "${train_sha256}" '.output_resolution == {schema_version:1,
    policy:"run-bound-rebuild",train_sha256:$train_sha256,run_id:"101",run_attempt:"12"}
  and (has("image_resolution") | not)' "${artifact_root}/${first_execution}/build-record.json" >/dev/null
# An identical retry of the same execution writes nothing new.
first_created="$(wc -l <"${temporary_directory}/put-objects.log")"
run_upload 12 "${base_implementation_revisions}"
[[ "$(wc -l <"${temporary_directory}/put-objects.log")" == "${first_created}" ]]
# The same execution still cannot replace its own bytes.
printf 'rebuilt bytes\n' >"${temporary_directory}/bundle/linux-64/example-26.10.00.conda"
if run_upload 12 "${base_implementation_revisions}" >/dev/null 2>&1; then
  echo "upload accepted different canonical package bytes for the same execution" >&2
  exit 1
fi
# A rebuild with identical inputs gets its own namespace and leaves the first intact.
run_upload 13 "${base_implementation_revisions}"
rebuilt_execution="$(execution_digest 13)"
if [[ "${rebuilt_execution}" == "${first_execution}" ]]; then
  echo "a rebuild with identical inputs reused the earlier execution's namespace" >&2
  exit 1
fi
cmp -s "${artifact_root}/${rebuilt_execution}/linux-64/example-26.10.00.conda" \
  "${temporary_directory}/bundle/linux-64/example-26.10.00.conda"
cmp -s "${artifact_root}/${first_execution}/linux-64/example-26.10.00.conda" \
  "${temporary_directory}/first-execution.conda"
# Only the execution binding differs; the inputs reuse discovery compares are identical.
jq -e -n --slurpfile first "${artifact_root}/${first_execution}/build-record.json" \
  --slurpfile rebuilt "${artifact_root}/${rebuilt_execution}/build-record.json" \
  '($first[0] | del(.output_resolution)) == ($rebuilt[0] | del(.output_resolution))' >/dev/null

# CI images use a producer-scoped declared recipe descriptor and a completed
# result pointer. Unrelated train locks stay in the original build record;
# they do not become part of this per-variant discovery identity.
jq -n \
  --argjson implementations "${base_implementation_revisions}" \
  --argjson repositories "${implementation_repositories}" \
  '{release_version:"26.12",
    release_units:[{id:"container:ci-images",artifact_family:"container",dependencies:[]}],
    source_revisions:{"ci-imgs":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    github_repositories:{"ci-imgs":"rapidsai/ci-imgs"},
    build_tool_revisions:{"dependency-file-generator":"1111111111111111111111111111111111111111",
      "rapids-build-backend":"2222222222222222222222222222222222222222",
      "rapids-cmake":"3333333333333333333333333333333333333333"},
    build_implementation_revisions:$implementations,
    build_implementation_repositories:$repositories,
    candidate_build_policy:{sccache:false},
    candidate_image_policy:{schema_version:1,mode:"retain",refresh_key:""}}' \
  >"${temporary_directory}/release-train.json"
train_sha256="$(jq -cSj 'del(.train_sha256)' "${temporary_directory}/release-train.json" | sha256sum | awk '{print $1}')"
mkdir -p "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}"
cp "${temporary_directory}/release-train.json" \
  "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/release-train.json"
bash "${repository_root}/release-candidate-dependencies/write-source-inputs.sh" \
  --train "${temporary_directory}/release-train.json" \
  --output "${temporary_directory}/source-inputs.json" --target-unit container:ci-images
jq -cnS --argjson source_inputs "$(cat "${temporary_directory}/source-inputs.json")" \
  --argjson repositories "${implementation_repositories}" --argjson versions "$(train_versions)" \
  '{schema_version:1,train_inputs:{lock_receipt_sha256:"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",variant_receipt_sha256:"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},build_policy:{sccache:false},build_implementation_repositories:$repositories,source_inputs:$source_inputs,versions:$versions}' \
  >"${temporary_directory}/candidate-build-inputs.json"
mkdir -p "${temporary_directory}/bundle/container"
printf 'resolved image archive bytes\n' >"${temporary_directory}/bundle/container/image.tar.gz"
jq '.source.repository="rapidsai/ci-imgs" | .source.artifact="ci-image"
  | .source.matrix={arch:"amd64",cuda_version:"12.9.2",python_version:"3.12"}
  | .entries=[{release_catalog_key:"container:ci-images",path:"container/image.tar.gz",
      package:{ecosystem:"container",name:"docker.io/rapidsai/ci-conda",version:"26.12",
        build:"26.12-cuda12.9.2-rockylinux8-py3.12-amd64",platform:"linux/amd64"}}]' \
  "${temporary_directory}/bundle/release-catalog-entries.conda.json" \
  >"${temporary_directory}/bundle/release-catalog-entries.ci-image.json"
run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" \
  "rapidsai/shared-actions" "${implementation_repositories}" "rapidsai/ci-imgs" "ci-image"
image_index="$(find "${temporary_directory}/s3/candidate-store/artifacts/ci-imgs/reuse-index" -name '*.json')"
test -f "${image_index}"
jq -e '.schema_version == 1
  and .image_build_inputs.resolution_policy == "retain-prior-resolved-environment"
  and .image_build_inputs.package.build == "26.12-cuda12.9.2-rockylinux8-py3.12-amd64"
  and .reference.source_run_id == "101" and .reference.source_run_attempt == "1"' "${image_index}" >/dev/null
image_descriptor_sha256="$(jq -cSj '.image_build_inputs' "${image_index}" | sha256sum | awk '{print $1}')"
[[ "${image_index}" == */"${image_descriptor_sha256}"/* ]]
[[ "$(tail -n 1 "${temporary_directory}/put-objects.log")" == "${image_index#"${temporary_directory}/s3/candidate-store/"}" ]]
image_record="$(jq -r '.reference.build_record_key' "${image_index}")"
jq -e '.packages[0].package.build == "26.12-cuda12.9.2-rockylinux8-py3.12-amd64"
  and .image_resolution.policy == "run-bound-rebuild"
  and .image_resolution.run_id == "101" and .image_resolution.run_attempt == "1"
  and .candidate_build_inputs.image_build_inputs.package.platform == "linux/amd64"' \
  "${temporary_directory}/s3/candidate-store/${image_record}" >/dev/null
image_created="$(wc -l <"${temporary_directory}/put-objects.log")"
run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" \
  "rapidsai/shared-actions" "${implementation_repositories}" "rapidsai/ci-imgs" "ci-image"
[[ "$(wc -l <"${temporary_directory}/put-objects.log")" == "${image_created}" ]]
# The same frozen recipe may produce different archive bytes on a new
# execution. Keep those outputs and their discovery pointers immutable.
image_record_digest="$(jq -r '.reference.build_input_digest' "${image_index}")"
image_first_index_digest="$(sha256sum "${image_index}" | awk '{print $1}')"
jq '.source.run_attempt="2"' "${temporary_directory}/bundle/release-catalog-entries.ci-image.json" \
  >"${temporary_directory}/new-image-catalog.json"
mv "${temporary_directory}/new-image-catalog.json" \
  "${temporary_directory}/bundle/release-catalog-entries.ci-image.json"
printf 'rebuilt image archive bytes\n' >"${temporary_directory}/bundle/container/image.tar.gz"
run_upload 2 "${base_implementation_revisions}" "" "" "260901120000" \
  "rapidsai/shared-actions" "${implementation_repositories}" "rapidsai/ci-imgs" "ci-image"
image_descriptor_path="${temporary_directory}/s3/candidate-store/artifacts/ci-imgs/reuse-index/${image_descriptor_sha256}"
image_second_index="$(find "${image_descriptor_path}" -name '101-2.json')"
test -f "${image_second_index}"
jq -e --arg digest "${image_record_digest}" \
  '.reference.build_input_digest != $digest
    and .reference.source_run_id == "101" and .reference.source_run_attempt == "2"' \
  "${image_second_index}" >/dev/null
jq '.source.run_id="202" | .source.run_attempt="1"' \
  "${temporary_directory}/bundle/release-catalog-entries.ci-image.json" \
  >"${temporary_directory}/new-image-catalog.json"
mv "${temporary_directory}/new-image-catalog.json" \
  "${temporary_directory}/bundle/release-catalog-entries.ci-image.json"
run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" \
  "rapidsai/shared-actions" "${implementation_repositories}" "rapidsai/ci-imgs" "ci-image" "202"
image_third_index="$(find "${image_descriptor_path}" -name '202-1.json')"
test -f "${image_third_index}"
jq -e --arg digest "${image_record_digest}" \
  '.reference.build_input_digest != $digest
    and .reference.source_run_id == "202" and .reference.source_run_attempt == "1"' \
  "${image_third_index}" >/dev/null
[[ "$(sha256sum "${image_index}" | awk '{print $1}')" == "${image_first_index_digest}" ]]
[[ "$(find "${image_descriptor_path}" -name '*.json' | wc -l | tr -d ' ')" == "3" ]]
image_created="$(wc -l <"${temporary_directory}/put-objects.log")"
mv "${temporary_directory}/bundle/container/image.tar.gz" "${temporary_directory}/missing-image.tar.gz"
jq '.source.run_id="303"' "${temporary_directory}/bundle/release-catalog-entries.ci-image.json" \
  >"${temporary_directory}/new-image-catalog.json"
mv "${temporary_directory}/new-image-catalog.json" \
  "${temporary_directory}/bundle/release-catalog-entries.ci-image.json"
if run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" \
  "rapidsai/shared-actions" "${implementation_repositories}" "rapidsai/ci-imgs" "ci-image" "303" >/dev/null 2>&1; then
  echo "image upload accepted a missing archive" >&2
  exit 1
fi
[[ "$(wc -l <"${temporary_directory}/put-objects.log")" == "${image_created}" ]]
# Explicit refresh may resolve different bytes with identical recipe, refresh
# key, locks and build date. Its execution generation changes the canonical
# namespace while the retention descriptor remains compatible.
jq '.candidate_image_policy.mode="refresh"' "${temporary_directory}/release-train.json" \
  >"${temporary_directory}/refresh-train.json"
mv "${temporary_directory}/refresh-train.json" "${temporary_directory}/release-train.json"
train_sha256="$(jq -cSj 'del(.train_sha256)' "${temporary_directory}/release-train.json" | sha256sum | awk '{print $1}')"
mkdir -p "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}"
cp "${temporary_directory}/release-train.json" \
  "${temporary_directory}/s3/candidate-store/train-state/${train_sha256}/release-train.json"
for refresh_run in 404 505; do
  printf 'refreshed image archive bytes %s\n' "${refresh_run}" >"${temporary_directory}/bundle/container/image.tar.gz"
  jq --arg run_id "${refresh_run}" '.source.run_id=$run_id' \
    "${temporary_directory}/bundle/release-catalog-entries.ci-image.json" \
    >"${temporary_directory}/new-image-catalog.json"
  mv "${temporary_directory}/new-image-catalog.json" \
    "${temporary_directory}/bundle/release-catalog-entries.ci-image.json"
  run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" \
    "rapidsai/shared-actions" "${implementation_repositories}" "rapidsai/ci-imgs" "ci-image" "${refresh_run}"
  refresh_index="$(find "${temporary_directory}/s3/candidate-store/artifacts/ci-imgs/reuse-index/${image_descriptor_sha256}" -name "${refresh_run}-1.json")"
  test -f "${refresh_index}"
  refresh_record="$(jq -r '.reference.build_record_key' "${refresh_index}")"
  jq -e --arg train_sha256 "${train_sha256}" --arg run_id "${refresh_run}" \
    '.image_resolution == {schema_version:1,policy:"explicit-refresh",train_sha256:$train_sha256,run_id:$run_id,run_attempt:"1"}' \
    "${temporary_directory}/s3/candidate-store/${refresh_record}" >/dev/null
done
[[ "$(find "${temporary_directory}/s3/candidate-store/artifacts/ci-imgs/reuse-index/${image_descriptor_sha256}" -name '*.json' | wc -l | tr -d ' ')" == "5" ]]
[[ "$(sha256sum "${image_index}" | awk '{print $1}')" == "${image_first_index_digest}" ]]
printf 'different bytes in the same refresh execution\n' >"${temporary_directory}/bundle/container/image.tar.gz"
if run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" \
  "rapidsai/shared-actions" "${implementation_repositories}" "rapidsai/ci-imgs" "ci-image" "505" >/dev/null 2>&1; then
  echo "refresh upload accepted changed bytes in the same execution" >&2
  exit 1
fi

# A build row with a reuse key is filed under it, by artifact and run; a key
# that does not match its record fails before anything is uploaded. The
# ci-image row is the one the state above is set up for.
row_key_file="${temporary_directory}/row-reuse-key.json"
printf '{"row":"example","schema_version":1}' >"${row_key_file}"
row_key="$(sha256sum "${row_key_file}" | awk '{print $1}')"
# What the same-run downloader recorded: the entry lists each artifact once, sorted.
same_run_inputs="${temporary_directory}/same-run-inputs.jsonl"
digest_b="$(printf 'b%.0s' $(seq 64))"
digest_a="$(printf 'a%.0s' $(seq 64))"
{
  printf '{"artifact":"z_cpp","build_input_digest":"%s"}\n' "${digest_b}"
  printf '{"artifact":"a_cpp","build_input_digest":"%s"}\n' "${digest_a}"
  printf '{"artifact":"z_cpp","build_input_digest":"%s"}\n' "${digest_b}"
} >"${same_run_inputs}"
RELEASE_CANDIDATE_ROW_REUSE_KEY="${row_key}" RELEASE_CANDIDATE_ROW_REUSE_KEY_FILE="${row_key_file}" \
  RELEASE_CANDIDATE_SAME_RUN_INPUTS="${same_run_inputs}" \
  run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" \
  "rapidsai/shared-actions" "${implementation_repositories}" "rapidsai/ci-imgs" "ci-image" 909 >/dev/null
row_index="${temporary_directory}/s3/candidate-store/artifacts/ci-imgs/row-reuse-index/${row_key}/ci-image/909-1.json"
test -f "${row_index}"
jq -e --arg key "${row_key}" '.schema_version == 1 and .row_reuse_key == $key and .key_record.row == "example"
  and .reference.source_run_id == "909" and .reference.source_artifact == "ci-image"
  and (.build_record_sha256 | test("^[0-9a-f]{64}$"))' "${row_index}" >/dev/null
jq -e --arg a "${digest_a}" --arg b "${digest_b}" \
  '.same_run_inputs == [{artifact: "a_cpp", build_input_digest: $a}, {artifact: "z_cpp", build_input_digest: $b}]' \
  "${row_index}" >/dev/null
# The key record is also filed under the row itself, for the reuse plan's "what changed".
row_digest="$(jq -cSj '{producer: .producer.repository, row: .row, entrypoint: .build.entrypoint}' "${row_key_file}" \
  | sha256sum | awk '{print $1}')"
row_history="${temporary_directory}/s3/candidate-store/artifacts/ci-imgs/row-reuse-history/${row_digest}/ci-image/909-1.json"
test -f "${row_history}"
jq -e --arg key "${row_key}" '.schema_version == 1 and .row_reuse_key == $key and .key_record.row == "example"
  and .run_id == "909" and .run_attempt == "1" and (.train_sha256 | test("^[0-9a-f]{64}$"))' "${row_history}" >/dev/null
# A keyed row without its record, or with a malformed one, fails before anything is uploaded.
for bad in missing malformed; do
  before_bad="$(wc -l <"${temporary_directory}/put-objects.log")"
  bad_record="${temporary_directory}/bad-same-run-inputs.jsonl"
  if [[ "${bad}" == missing ]]; then
    rm -f "${bad_record}"
  else
    printf '{"artifact":"../x","build_input_digest":"%s"}\n' "${digest_a}" >"${bad_record}"
  fi
  if RELEASE_CANDIDATE_ROW_REUSE_KEY="${row_key}" RELEASE_CANDIDATE_ROW_REUSE_KEY_FILE="${row_key_file}" \
    RELEASE_CANDIDATE_SAME_RUN_INPUTS="${bad_record}" \
    run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" \
    "rapidsai/shared-actions" "${implementation_repositories}" "rapidsai/ci-imgs" "ci-image" 911 >/dev/null 2>&1; then
    echo "upload accepted a keyed row with a ${bad} same-run input record" >&2
    exit 1
  fi
  [[ "$(wc -l <"${temporary_directory}/put-objects.log")" == "${before_bad}" ]]
done
before_mismatch="$(wc -l <"${temporary_directory}/put-objects.log")"
if RELEASE_CANDIDATE_ROW_REUSE_KEY="$(printf 'b%.0s' $(seq 64))" RELEASE_CANDIDATE_ROW_REUSE_KEY_FILE="${row_key_file}" \
  run_upload 1 "${base_implementation_revisions}" "" "" "260901120000" \
  "rapidsai/shared-actions" "${implementation_repositories}" "rapidsai/ci-imgs" "ci-image" 910 >/dev/null 2>&1; then
  echo "upload accepted a row reuse key that does not match its record" >&2
  exit 1
fi
[[ "$(wc -l <"${temporary_directory}/put-objects.log")" == "${before_mismatch}" ]]
