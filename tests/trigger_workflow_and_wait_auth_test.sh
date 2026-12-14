#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

# Tests GitHub App authentication in trigger-workflow-and-wait: input
# validation, JWT signing, installation-token minting and renewal, and the
# bot actor filter. curl is replaced by a stub that records each request, so
# no test reaches GitHub.

set -euo pipefail

repository_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
temporary_directory="$(mktemp -d)"
trap 'rm -rf "${temporary_directory}"' EXIT

stub_log="${temporary_directory}/curl.log"
mint_count="${temporary_directory}/mint-count"
export stub_log mint_count

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# Stub for curl: logs "METHOD URL AUTHORIZATION [DATA]" and answers the
# endpoints the action calls.
curl() {
  local method=GET url="" auth="" data=""
  while [ "$#" -gt 0 ]
  do
    case "$1" in
      -X) method=$2; shift 2 ;;
      -H)
        case "$2" in Authorization:*) auth=$2 ;; esac
        shift 2
        ;;
      --data) data=$2; method=POST; shift 2 ;;
      http*) url=$1; shift ;;
      *) shift ;;
    esac
  done
  printf '%s %s %s %s\n' "$method" "$url" "$auth" "$data" >>"${stub_log}"
  case "$url" in
    */repos/rapidsai/rmm/installation)
      echo '{"id": 42}'
      ;;
    */app/installations/42/access_tokens)
      local count
      count=$(( $(cat "${mint_count}" 2>/dev/null || echo 0) + 1 ))
      echo "$count" >"${mint_count}"
      jq -cn --arg token "minted-token-${count}" --arg expires_at "${STUB_EXPIRES_AT}" \
        '{token: $token, expires_at: $expires_at}'
      ;;
    */app)
      echo '{"slug": "test-app"}'
      ;;
    */actions/workflows/build.yaml/runs*)
      echo '{"workflow_runs": [{"id": 7}]}'
      ;;
    *)
      echo "unexpected URL: $url" >&2
      return 22
      ;;
  esac
}
export -f curl

reset_inputs() {
  : >"${stub_log}"
  rm -f "${mint_count}"
  export INPUT_OWNER=rapidsai
  export INPUT_REPO=rmm
  export INPUT_WORKFLOW_FILE_NAME=build.yaml
  export INPUT_GITHUB_TOKEN=""
  export INPUT_APP_CLIENT_ID=""
  export INPUT_APP_PRIVATE_KEY=""
  export INPUT_GITHUB_USER=""
  # The runner passes every declared input to a Docker action, empty if unset.
  export INPUT_REF="" INPUT_WAIT_INTERVAL="" INPUT_CLIENT_PAYLOAD="" \
    INPUT_PROPAGATE_FAILURE="" INPUT_TRIGGER_WORKFLOW="" INPUT_WAIT_WORKFLOW="" \
    INPUT_SUMMARIZE=""
  export STUB_EXPIRES_AT
  STUB_EXPIRES_AT="$(date -u -d '+1 hour' +%Y-%m-%dT%H:%M:%SZ)"
}

# Run validate_args in a subshell; print its output and return its status.
validate() {
  (
    # shellcheck disable=SC2030
    export TRIGGER_WORKFLOW_AND_WAIT_SOURCE_ONLY=true
    # shellcheck source=/dev/null
    source "${repository_root}/trigger-workflow-and-wait/entrypoint.sh"
    validate_args
  )
}

expect_rejected() {
  local description=$1 expected_message=$2 output
  if output=$(validate 2>&1)
  then
    fail "${description}: validate_args accepted the inputs"
  fi
  grep -Fq "${expected_message}" <<<"${output}" ||
    fail "${description}: missing error '${expected_message}' in: ${output}"
  [ ! -s "${stub_log}" ] || fail "${description}: made API calls: $(cat "${stub_log}")"
}

openssl genrsa -out "${temporary_directory}/app-key.pem" 2048 2>/dev/null
openssl rsa -in "${temporary_directory}/app-key.pem" -pubout \
  -out "${temporary_directory}/app-pub.pem" 2>/dev/null
app_key="$(cat "${temporary_directory}/app-key.pem")"

# --- Input validation: every rejection happens before any API call. -------

reset_inputs
INPUT_GITHUB_TOKEN=pat INPUT_APP_CLIENT_ID=Iv23liExample INPUT_APP_PRIVATE_KEY="${app_key}"
expect_rejected "token and app credentials together" "not both"

reset_inputs
expect_rejected "no credentials" "'github_token' is required"

reset_inputs
INPUT_APP_CLIENT_ID=Iv23liExample
expect_rejected "client ID without key" "'github_token' is required"

reset_inputs
INPUT_APP_PRIVATE_KEY="${app_key}"
expect_rejected "key without client ID" "'github_token' is required"

reset_inputs
# shellcheck disable=SC2016 # the literal "$(id)" is the hostile input
INPUT_APP_CLIENT_ID='Iv23li$(id)' INPUT_APP_PRIVATE_KEY="${app_key}"
expect_rejected "client ID with shell characters" "is not a GitHub App client ID"

reset_inputs
INPUT_APP_CLIENT_ID='12ab' INPUT_APP_PRIVATE_KEY="${app_key}"
expect_rejected "non-numeric app ID" "is not a GitHub App client ID"

reset_inputs
INPUT_REPO='rmm/../../user' INPUT_GITHUB_TOKEN=pat
expect_rejected "repo with a path" "may contain only"

reset_inputs
INPUT_OWNER=$'rapidsai\nevil' INPUT_GITHUB_TOKEN=pat
expect_rejected "owner with a newline" "may contain only"

reset_inputs
INPUT_GITHUB_TOKEN=pat
validate >/dev/null || fail "a token alone was rejected"

reset_inputs
INPUT_APP_CLIENT_ID=Iv23liExample INPUT_APP_PRIVATE_KEY="${app_key}"
validate >/dev/null || fail "app credentials alone were rejected"

reset_inputs
INPUT_APP_CLIENT_ID=123456 INPUT_APP_PRIVATE_KEY="${app_key}"
validate >/dev/null || fail "a numeric app ID was rejected"

# --- App flow: run the functions in this shell. ----------------------------

reset_inputs
export INPUT_APP_CLIENT_ID=Iv23liExample
export INPUT_APP_PRIVATE_KEY="${app_key}"
# shellcheck disable=SC2031
export TRIGGER_WORKFLOW_AND_WAIT_SOURCE_ONLY=true
# shellcheck source=/dev/null
source "${repository_root}/trigger-workflow-and-wait/entrypoint.sh"
# The entrypoint uses set -e only; restore this test's stricter options.
set -euo pipefail
validate_args
# setup_auth sets an EXIT trap for its key directory; keep ours as well.
setup_auth
# shellcheck disable=SC2154
trap 'rm -rf "${temporary_directory}" "${auth_dir}"' EXIT

# The JWT is RS256-signed by the App key and names the client ID as issuer.
jwt="$(app_jwt)"
IFS=. read -r jwt_header jwt_payload jwt_signature <<<"${jwt}"
b64url_decode() {
  local value
  value="$(printf '%s' "$1" | tr '_-' '/+')"
  while [ $(( ${#value} % 4 )) -ne 0 ]; do value="${value}="; done
  printf '%s' "${value}" | openssl base64 -d -A
}
b64url_decode "${jwt_signature}" >"${temporary_directory}/jwt.sig"
printf '%s.%s' "${jwt_header}" "${jwt_payload}" |
  openssl dgst -sha256 -verify "${temporary_directory}/app-pub.pem" \
    -signature "${temporary_directory}/jwt.sig" >/dev/null ||
  fail "JWT signature does not verify with the App public key"
b64url_decode "${jwt_header}" | jq -e '.alg == "RS256"' >/dev/null ||
  fail "JWT header is not RS256"
b64url_decode "${jwt_payload}" |
  jq -e '.iss == "Iv23liExample" and (.exp - .iat) == 600 and .iat < now' >/dev/null ||
  fail "JWT claims are wrong: $(b64url_decode "${jwt_payload}")"

# setup_auth minted one token, narrowed to this repository and to Actions.
[ "$(cat "${mint_count}")" = 1 ] || fail "setup_auth minted $(cat "${mint_count}") tokens"
grep -F '/app/installations/42/access_tokens' "${stub_log}" |
  grep -Fq '{"repositories":["rmm"],"permissions":{"actions":"write"}}' ||
  fail "token request is not narrowed: $(cat "${stub_log}")"
[ "$(stat -c %a "${auth_dir}/app-key.pem" 2>/dev/null || stat -f %Lp "${auth_dir}/app-key.pem")" = 600 ] ||
  fail "the private key file is readable by others"

# The actor filter defaults to the App's bot login, URL-encoded.
[ "${INPUT_GITHUB_USER}" = "test-app[bot]" ] || fail "github_user is '${INPUT_GITHUB_USER}'"
runs="$(get_workflow_runs 2026-01-01T00:00:00Z main 2>/dev/null)"
[ "${runs}" = 7 ] || fail "get_workflow_runs returned '${runs}'"
grep -F '/actions/workflows/build.yaml/runs' "${stub_log}" | grep -Fq 'actor=test-app%5Bbot%5D' ||
  fail "actor is not encoded: $(grep -F /runs "${stub_log}")"
grep -F '/actions/workflows/build.yaml/runs' "${stub_log}" |
  grep -Fq 'Authorization: Bearer minted-token-1' || fail "api did not use the minted token"

# A token far from expiry is reused; one inside the renewal margin is renewed.
[ "$(current_token)" = minted-token-1 ] || fail "current_token did not reuse the token"
[ "$(cat "${mint_count}")" = 1 ] || fail "a fresh token was renewed"
STUB_EXPIRES_AT="$(date -u -d '+1 hour' +%Y-%m-%dT%H:%M:%SZ)"
date -u -d '+5 minutes' +%s >"${auth_dir}/token-expires"
[ "$(current_token 2>/dev/null)" = minted-token-2 ] || fail "an expiring token was not renewed"
[ "$(cat "${mint_count}")" = 2 ] || fail "renewal minted $(cat "${mint_count}") tokens in total"
# The renewal is visible to later calls made from other subshells.
[ "$(current_token)" = minted-token-2 ] || fail "the renewed token was not kept"

# A failed mint fails the call instead of reusing the expired token.
date -u -d '-1 minute' +%s >"${auth_dir}/token-expires"
STUB_EXPIRES_AT="not-a-date"
if current_token >/dev/null 2>&1
then
  fail "current_token succeeded after a failed renewal"
fi

# A token input never mints.
: >"${stub_log}"
INPUT_GITHUB_TOKEN=pat
[ "$(current_token)" = pat ] || fail "current_token ignored github_token"
[ ! -s "${stub_log}" ] || fail "token mode made API calls"

echo "trigger-workflow-and-wait auth tests passed"
