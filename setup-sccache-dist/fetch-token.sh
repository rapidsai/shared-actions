#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
#
# Fetch the sccache-dist auth token and append it to $GITHUB_ENV.
#
# Two fetches: a GitHub OIDC token for audience token.rapids.nvidia.com, then the exchange for
# the sccache-dist token. Each is retried. Exhausted retries, or an empty / "null" / multi-line
# token, fail the step before anything is written: release run 46698731514 got a 504 then a 400
# from this service inside a heredoc, the step stayed green with an empty token, and sccache died
# minutes later with "SCCACHE_DIST_AUTH: missing field `token`".
#
# Environment:
#   ACTIONS_ID_TOKEN_REQUEST_URL / ACTIONS_ID_TOKEN_REQUEST_TOKEN  set by GitHub Actions (required)
#   GITHUB_ENV                                                      file to append to (required)
#   SCCACHE_TOKEN_EXCHANGE_URL         token exchange endpoint (default: production)
#   SCCACHE_TOKEN_RETRY_DELAYS         seconds to wait between attempts, space separated; the number
#                                      of attempts is one more than the number of delays
#                                      (default "5 10": 3 attempts, 5 s then 10 s backoff)
#
# curl follows redirects (-L) as the inline command did; it drops the Authorization header on a cross-host redirect.
# Tokens are never printed except as the ::add-mask:: workflow command, and never put on a
# command line: authorization headers go through a 0600 temporary file.

set -euo pipefail

: "${ACTIONS_ID_TOKEN_REQUEST_URL:?ACTIONS_ID_TOKEN_REQUEST_URL is required (the job needs id-token: write)}"
: "${ACTIONS_ID_TOKEN_REQUEST_TOKEN:?ACTIONS_ID_TOKEN_REQUEST_TOKEN is required (the job needs id-token: write)}"
: "${GITHUB_ENV:?GITHUB_ENV is required}"

exchange_url="${SCCACHE_TOKEN_EXCHANGE_URL:-https://token.rapids.nvidia.com/gh/token/exchange}"
read -r -a delays <<<"${SCCACHE_TOKEN_RETRY_DELAYS-5 10}"
attempts=$((${#delays[@]} + 1))

work_dir="$(mktemp -d)"
trap 'rm -rf "${work_dir}"' EXIT

die() {
  echo "setup-sccache-dist: $*" >&2
  exit 1
}

# fetch_json LABEL AUTH_SCHEME CREDENTIAL URL JQ_FIELD
# Prints the extracted field on success. Retries transport errors, non-2xx statuses and responses
# without a usable field. Prints nothing but the field on stdout; diagnostics go to stderr.
fetch_field() {
  local label="$1" scheme="$2" credential="$3" url="$4" field="$5"
  local header_file="${work_dir}/header" body_file="${work_dir}/body"
  local attempt status curl_exit value reason
  (umask 077 && printf 'header = "Authorization: %s %s"\n' "${scheme}" "${credential}" >"${header_file}")
  for ((attempt = 1; attempt <= attempts; attempt++)); do
    curl_exit=0
    status="$(curl -sSL --config "${header_file}" -o "${body_file}" -w '%{http_code}' "${url}" 2>"${work_dir}/curl-error")" || curl_exit=$?
    value=""
    reason=""
    if ((curl_exit != 0)); then
      reason="curl exit ${curl_exit}"
    elif [[ ! "${status}" =~ ^2[0-9][0-9]$ ]]; then
      reason="HTTP ${status}"
    else
      value="$(jq -er --arg f "${field}" '.[$f] | select(type == "string" and . != "" and . != "null")' "${body_file}" 2>/dev/null)" || value=""
      [[ -n "${value}" ]] || reason="HTTP ${status} without a usable ${field} in the response"
    fi
    if [[ -z "${reason}" ]]; then
      printf '%s' "${value}"
      return 0
    fi
    if ((attempt == attempts)); then
      die "${label} failed after ${attempts} attempts; last: ${reason}"
    fi
    echo "setup-sccache-dist: ${label} attempt ${attempt} of ${attempts} failed (${reason}); retrying in ${delays[attempt - 1]}s" >&2
    sleep "${delays[attempt - 1]}"
  done
}

oidc_token="$(fetch_field "GitHub OIDC token request" bearer "${ACTIONS_ID_TOKEN_REQUEST_TOKEN}" \
  "${ACTIONS_ID_TOKEN_REQUEST_URL}&audience=token.rapids.nvidia.com" value)"
echo "::add-mask::${oidc_token}"

sccache_token="$(fetch_field "sccache-dist token exchange" Bearer "${oidc_token}" "${exchange_url}" token)"
# Mask before the value goes anywhere else.
echo "::add-mask::${sccache_token}"

# A newline would let the value inject further GITHUB_ENV lines.
if [[ "${sccache_token}" == *$'\n'* || "${sccache_token}" == *$'\r'* ]]; then
  die "sccache-dist token exchange returned a multi-line token"
fi

printf 'SCCACHE_DIST_AUTH_TOKEN=%s\n' "${sccache_token}" >>"${GITHUB_ENV}"
echo "setup-sccache-dist: SCCACHE_DIST_AUTH_TOKEN written to GITHUB_ENV (masked)"
