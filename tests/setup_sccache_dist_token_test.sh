#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
#
# Tests for the sccache-dist token step. Regression for release run 46698731514, where a
# 504 then a 400 from the token service left the step green with an empty
# SCCACHE_DIST_AUTH_TOKEN and sccache died minutes later. The tests run the action's own
# `run:` block with a stubbed curl, so they cover the wiring as well as fetch-token.sh.

set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
action_dir="${root}/setup-sccache-dist"
temporary_directory="$(mktemp -d)"
trap 'rm -rf "${temporary_directory}"' EXIT

# Fake secrets, only ever used against the stub.
fake_oidc="fake-oidc-value-aaaa1111"
fake_token="fake-exchanged-value-bbbb2222"

stub_bin="${temporary_directory}/bin"
mkdir -p "${stub_bin}"
cat >"${stub_bin}/curl" <<'STUB'
#!/usr/bin/env bash
# Replays "<status|EXIT> <body>" lines from $STUB_CURL_SCRIPT, one line per call.
set -euo pipefail
calls=$(( $(cat "${STUB_CURL_STATE}" 2>/dev/null || echo 0) + 1 ))
echo "${calls}" >"${STUB_CURL_STATE}"
line="$(sed -n "${calls}p" "${STUB_CURL_SCRIPT}")"
[[ -n "${line}" ]] || { echo "stub curl: no scripted response for call ${calls}" >&2; exit 99; }
status="${line%% *}"
body="${line#* }"
output=""
write_out=""
fail_on_http_error=0
while (($#)); do
  case "$1" in
    -o) output="$2"; shift ;;
    -w) write_out="$2"; shift ;;
    --*) ;;
    -*f*) fail_on_http_error=1 ;;
    *) ;;
  esac
  shift
done
if [[ "${status}" == EXIT ]]; then
  echo "curl: (7) Failed to connect" >&2
  exit 7
fi
if ((fail_on_http_error)) && ((status >= 400)); then
  echo "curl: (22) The requested URL returned error: ${status}" >&2
  exit 22
fi
if [[ -n "${output}" ]]; then printf '%s' "${body}" >"${output}"; else printf '%s' "${body}"; fi
if [[ -n "${write_out}" ]]; then printf '%s' "${status}"; fi
exit 0
STUB
chmod +x "${stub_bin}/curl"

# Extract the action's run block so the test exercises the shipped wiring.
run_block="${temporary_directory}/run-block.sh"
sed -n '/^      run: |/,$p' "${action_dir}/action.yml" | tail -n +2 | sed 's/^        //' >"${run_block}"

# run_case NAME responses... : runs the step; sets $case_dir, $case_status.
run_case() {
  local name="$1"
  shift
  case_dir="${temporary_directory}/${name}"
  mkdir -p "${case_dir}"
  printf '%s\n' "$@" >"${case_dir}/script"
  : >"${case_dir}/github_env"
  case_status=0
  PATH="${stub_bin}:${PATH}" \
    STUB_CURL_SCRIPT="${case_dir}/script" \
    STUB_CURL_STATE="${case_dir}/state" \
    GITHUB_ENV="${case_dir}/github_env" \
    GITHUB_ACTION_PATH="${action_dir}" \
    SCCACHE_TOKEN_RETRY_DELAYS="0 0" \
    ACTIONS_ID_TOKEN_REQUEST_TOKEN="request-credential" \
    ACTIONS_ID_TOKEN_REQUEST_URL="https://token.invalid/oidc?api-version=2" \
    SCCACHE_REPO=rapidsai/sccache SCCACHE_VERSION=latest SCCACHE_ERROR_LOG=/tmp/s.log \
    SCCACHE_SERVER_LOG=sccache=debug SCCACHE_DIST_FALLBACK_TO_LOCAL_COMPILE=false \
    SCCACHE_DIST_MAX_RETRIES=inf SCCACHE_DIST_REQUEST_TIMEOUT=7140 \
    GHA_RUN_ID=1 GHA_RUN_ATTEMPT=1 \
    bash -e "${run_block}" >"${case_dir}/stdout" 2>"${case_dir}/stderr" || case_status=$?
}

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

assert_no_token_leak() {
  # The only place a token may appear in the log is its own ::add-mask:: command.
  local value
  for value in "${fake_oidc}" "${fake_token}"; do
    if grep -h -F -- "${value}" "${case_dir}/stdout" "${case_dir}/stderr" | grep -v -F -x -- "::add-mask::${value}" >/dev/null; then
      fail "${case_dir##*/}: a token appeared in the log outside ::add-mask::"
    fi
  done
}

assert_nothing_written() {
  [[ ! -s "${case_dir}/github_env" ]] || fail "${case_dir##*/}: GITHUB_ENV was written: $(cut -d= -f1 "${case_dir}/github_env" | tr '\n' ' ')"
}

oidc_ok="200 {\"value\":\"${fake_oidc}\"}"
exchange_ok="200 {\"token\":\"${fake_token}\"}"

# 1. Live failure (run 46698731514): 504 then 400. Every attempt fails, the step must fail.
run_case live-504-400 \
  "504 upstream" "400 bad" "504 upstream" "400 bad" "504 upstream" "400 bad"
((case_status != 0)) || fail "504 then 400 reported success"
assert_nothing_written
grep -q 'SCCACHE_DIST_AUTH_TOKEN' "${case_dir}/github_env" && fail "empty token was written"
grep -F -- 'after 3 attempts' "${case_dir}/stderr" >/dev/null || fail "no clear exhaustion message"
grep -E -- 'HTTP (504|400)' "${case_dir}/stderr" >/dev/null || fail "message lacks the HTTP status"
assert_no_token_leak

# 2. Success path: token written, other env lines kept, token masked first.
run_case success "${oidc_ok}" "${exchange_ok}"
((case_status == 0)) || fail "success path failed: $(cat "${case_dir}/stderr")"
grep -F -x -- "SCCACHE_DIST_AUTH_TOKEN=${fake_token}" "${case_dir}/github_env" >/dev/null || fail "token not written"
for expected in SCCACHE_DIST_AUTH_TYPE=token SCCACHE_REPO=rapidsai/sccache SCCACHE_VERSION=latest \
  SCCACHE_ERROR_LOG=/tmp/s.log SCCACHE_SERVER_LOG=sccache=debug SCCACHE_DIST_FALLBACK_TO_LOCAL_COMPILE=false \
  SCCACHE_DIST_MAX_RETRIES=inf SCCACHE_DIST_REQUEST_TIMEOUT=7140; do
  grep -F -x -- "${expected}" "${case_dir}/github_env" >/dev/null || fail "missing env line ${expected}"
done
grep -E -q '^GHA_CACHE_SLUG=1-1-' "${case_dir}/github_env" || fail "missing GHA_CACHE_SLUG"
[[ "$(grep -n -F -x -- "::add-mask::${fake_token}" "${case_dir}/stdout" | head -1 | cut -d: -f1)" != "" ]] || fail "token was not masked"
assert_no_token_leak

# 3. Transient 504 on each fetch, then success: retried.
run_case transient "504 upstream" "${oidc_ok}" "504 upstream" "${exchange_ok}"
((case_status == 0)) || fail "transient 504 was not retried to success: $(cat "${case_dir}/stderr")"
grep -F -x -- "SCCACHE_DIST_AUTH_TOKEN=${fake_token}" "${case_dir}/github_env" >/dev/null || fail "token missing after retry"
[[ "$(cat "${case_dir}/state")" == 4 ]] || fail "expected 4 curl calls, saw $(cat "${case_dir}/state")"
assert_no_token_leak

# 4. Exhausted retries on the OIDC fetch, curl transport error: fail, write nothing.
run_case exhausted-oidc "EXIT x" "EXIT x" "EXIT x"
((case_status != 0)) || fail "exhausted OIDC retries reported success"
assert_nothing_written
grep -F -- 'curl exit 7' "${case_dir}/stderr" >/dev/null || fail "message lacks the curl exit code"
[[ "$(cat "${case_dir}/state")" == 3 ]] || fail "expected exactly 3 attempts"

# 5. Exhausted retries on the exchange fetch: fail, write nothing, OIDC token not leaked.
run_case exhausted-exchange "${oidc_ok}" "503 x" "503 x" "503 x"
((case_status != 0)) || fail "exhausted exchange retries reported success"
assert_nothing_written
assert_no_token_leak

# 6. Empty, null or missing token in an HTTP 200 response is refused.
for bad in '{"token":""}' '{"token":null}' '{}' 'not json'; do
  run_case "bad-token" "${oidc_ok}" "200 ${bad}"
  ((case_status != 0)) || fail "accepted exchange response ${bad}"
  assert_nothing_written
  grep -F -- 'token' "${case_dir}/stderr" >/dev/null || fail "no explanation for ${bad}"
  rm -rf "${case_dir}"
done
run_case empty-oidc '200 {"value":""}'
((case_status != 0)) || fail "accepted an empty OIDC token"
assert_nothing_written

# 7. A token containing a newline could inject a GITHUB_ENV line: refused.
run_case newline-token "${oidc_ok}" '200 {"token":"abc\nINJECTED=1"}'
((case_status != 0)) || fail "accepted a multi-line token"
assert_nothing_written

echo "setup-sccache-dist token tests passed."
