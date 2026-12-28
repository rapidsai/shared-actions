#!/usr/bin/env bash
# Copyright (c) 2024-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

set -e

usage_docs() {
  echo ""
  echo "Usage:"
  echo ""
  echo "- uses: rapidsai/shared-actions/trigger-workflow-and-wait"
  echo "  with:"
  echo "    owner: rapidsai"
  echo "    repo: rmm"
  echo "    github_token: \${{ secrets.GITHUB_PERSONAL_ACCESS_TOKEN }}"
  echo "    workflow_file_name: build.yaml"
}
GITHUB_API_URL="${API_URL:-https://api.github.com}"
GITHUB_SERVER_URL="${SERVER_URL:-https://github.com}"

validate_args() {
  wait_interval=10 # Waits for 10 seconds
  if [ "${INPUT_WAIT_INTERVAL}" ]
  then
    wait_interval=${INPUT_WAIT_INTERVAL}
  fi

  propagate_failure=true
  if [ -n "${INPUT_PROPAGATE_FAILURE}" ]
  then
    propagate_failure=${INPUT_PROPAGATE_FAILURE}
  fi

  trigger_workflow=true
  if [ -n "${INPUT_TRIGGER_WORKFLOW}" ]
  then
    trigger_workflow=${INPUT_TRIGGER_WORKFLOW}
  fi

  wait_workflow=true
  if [ -n "${INPUT_WAIT_WORKFLOW}" ]
  then
    wait_workflow=${INPUT_WAIT_WORKFLOW}
  fi

  summarize=false
  if [ -n "${INPUT_SUMMARIZE}" ]
  then
    summarize=${INPUT_SUMMARIZE}
  fi

  if [ -z "${INPUT_OWNER}" ]
  then
    echo "Error: 'owner' input is required."
    usage_docs
    exit 1
  fi

  if [ -z "${INPUT_REPO}" ]
  then
    echo "Error: 'repo' input is required."
    usage_docs
    exit 1
  fi

  # Owner and repo go into API paths; accept only GitHub name characters.
  for name in "${INPUT_OWNER}" "${INPUT_REPO}"
  do
    case "$name" in
      *[!A-Za-z0-9_.-]*)
        echo "Error: 'owner' and 'repo' may contain only letters, digits, '.', '_' and '-'."
        exit 1
        ;;
    esac
  done

  # Exactly one way to authenticate: a token, or GitHub App credentials.
  if [ -n "${INPUT_GITHUB_TOKEN}" ]
  then
    if [ -n "${INPUT_APP_CLIENT_ID}${INPUT_APP_PRIVATE_KEY}" ]
    then
      echo "Error: give either 'github_token' or 'app_client_id' with 'app_private_key', not both."
      usage_docs
      exit 1
    fi
  elif [ -z "${INPUT_APP_CLIENT_ID}" ] || [ -z "${INPUT_APP_PRIVATE_KEY}" ]
  then
    echo "Error: 'github_token' is required, unless both 'app_client_id' and 'app_private_key' are given."
    usage_docs
    exit 1
  else
    case "${INPUT_APP_CLIENT_ID}" in
      Iv*[!0-9A-Za-z.]*|Iv)
        echo "Error: 'app_client_id' is not a GitHub App client ID (Iv...) or numeric app ID."
        exit 1
        ;;
      Iv*) ;;
      *[!0-9]*)
        echo "Error: 'app_client_id' is not a GitHub App client ID (Iv...) or numeric app ID."
        exit 1
        ;;
    esac
  fi

  if [ -z "${INPUT_WORKFLOW_FILE_NAME}" ]
  then
    echo "Error: 'workflow_file_name' input is required."
    usage_docs
    exit 1
  fi

  client_payload=$(echo '{}' | jq -c)
  if [ "${INPUT_CLIENT_PAYLOAD}" ]
  then
    client_payload=$(echo "${INPUT_CLIENT_PAYLOAD}" | jq -c)
  fi

  ref="main"
  if [ "$INPUT_REF" ]
  then
    ref="${INPUT_REF}"
  fi
}

# shellcheck disable=SC2329
lets_wait() {
  echo "Sleeping for ${wait_interval} seconds"
  sleep "$wait_interval"
}

# GitHub App authentication.
#
# Installation tokens expire one hour after they are minted, and downstream
# builds often run for longer. The current token lives in a file because api()
# usually runs inside a command substitution, where variable changes do not
# reach the parent shell. It is renewed when fewer than TOKEN_RENEW_MARGIN
# seconds remain.
TOKEN_RENEW_MARGIN="${TOKEN_RENEW_MARGIN:-600}"

base64url() {
  openssl base64 -A | tr '+/' '-_' | tr -d '='
}

app_jwt() {
  now=$(date +%s)
  header=$(printf '%s' '{"alg":"RS256","typ":"JWT"}' | base64url)
  # Backdate iat for clock skew; GitHub rejects exp more than 10 minutes out.
  payload=$(jq -cn --arg iss "${INPUT_APP_CLIENT_ID}" --argjson now "$now" \
    '{iat: ($now - 60), exp: ($now + 540), iss: $iss}' | base64url)
  signature=$(printf '%s.%s' "$header" "$payload" |
    openssl dgst -sha256 -binary -sign "${auth_dir}/app-key.pem" | base64url)
  if [ -z "$signature" ]
  then
    echo >&2 "Error: could not sign the GitHub App JWT; check 'app_private_key'."
    return 1
  fi
  printf '%s.%s.%s\n' "$header" "$payload" "$signature"
}

app_api() {
  method=$1; app_path=$2; shift 2
  jwt=$(app_jwt) || return 1
  if ! app_response=$(curl --fail-with-body -sSL -X "$method" \
      "${GITHUB_API_URL}${app_path}" \
      -H "Authorization: Bearer ${jwt}" \
      -H 'Accept: application/vnd.github+json' \
      "$@")
  then
    echo >&2 "Error: GitHub App API call failed: ${method} ${app_path}"
    echo >&2 "response: $app_response"
    return 1
  fi
  printf '%s\n' "$app_response"
}

mint_installation_token() {
  installation=$(app_api GET "/repos/${INPUT_OWNER}/${INPUT_REPO}/installation") || return 1
  if ! installation_id=$(printf '%s' "$installation" | jq -er '.id')
  then
    echo >&2 "Error: the GitHub App is not installed on ${INPUT_OWNER}/${INPUT_REPO}."
    return 1
  fi
  # Narrow the token to this one repository and to Actions, which is all the
  # dispatch and run-status calls need.
  request=$(jq -cn --arg repo "${INPUT_REPO}" \
    '{repositories: [$repo], permissions: {actions: "write"}}')
  minted=$(app_api POST "/app/installations/${installation_id}/access_tokens" \
    -H 'Content-Type: application/json' --data "$request") || return 1
  if ! token=$(printf '%s' "$minted" | jq -er '.token') ||
     ! expires_at=$(printf '%s' "$minted" | jq -er '.expires_at') ||
     ! expires_epoch=$(date -u -d "$expires_at" +%s)
  then
    echo >&2 "Error: unexpected response when minting an installation token."
    return 1
  fi
  (
    umask 077
    printf '%s\n' "$token" >"${auth_dir}/token"
    printf '%s\n' "$expires_epoch" >"${auth_dir}/token-expires"
  )
  echo >&2 "Minted a GitHub App installation token for ${INPUT_OWNER}/${INPUT_REPO}, valid until ${expires_at}."
}

current_token() {
  if [ -n "${INPUT_GITHUB_TOKEN}" ]
  then
    printf '%s\n' "${INPUT_GITHUB_TOKEN}"
    return
  fi
  expires_epoch=$(cat "${auth_dir}/token-expires")
  if [ $((expires_epoch - $(date +%s))) -lt "${TOKEN_RENEW_MARGIN}" ]
  then
    mint_installation_token || return 1
  fi
  cat "${auth_dir}/token"
}

setup_auth() {
  if [ -n "${INPUT_GITHUB_TOKEN}" ]
  then
    return
  fi
  auth_dir=$(mktemp -d)
  trap 'rm -rf "${auth_dir}"' EXIT
  (
    umask 077
    printf '%s\n' "${INPUT_APP_PRIVATE_KEY}" >"${auth_dir}/app-key.pem"
  )
  mint_installation_token || exit 1
  # Runs dispatched with an App token are attributed to "<app-slug>[bot]".
  if [ -z "${INPUT_GITHUB_USER}" ]
  then
    app=$(app_api GET /app) || exit 1
    slug=$(printf '%s' "$app" | jq -er '.slug') || exit 1
    INPUT_GITHUB_USER="${slug}[bot]"
  fi
}

api() {
  path=$1; shift
  bearer=$(current_token) || exit 1
  if response=$(curl --fail-with-body -sSL \
      "${GITHUB_API_URL}/repos/${INPUT_OWNER}/${INPUT_REPO}/actions/$path" \
      -H "Authorization: Bearer ${bearer}" \
      -H 'Accept: application/vnd.github.v3+json' \
      -H 'Content-Type: application/json' \
      "$@")
  then
    echo "$response"
  else
    echo >&2 "api failed:"
    echo >&2 "path: $path"
    echo >&2 "response: $response"
    if [[ "$response" == *'"Server Error"'* ]]; then
      echo "Server error - trying again"
    else
      exit 1
    fi
  fi
}

lets_wait() {
  local interval=${1:-$wait_interval}
  echo >&2 "Sleeping for $interval seconds"
  sleep "$interval"
}

# Return the ids of the most recent workflow runs, optionally filtered by user
get_workflow_runs() {
  since=${1:?}
  ref=${2:?}

  actor=""
  if [ -n "${INPUT_GITHUB_USER}" ]
  then
    # Encode the login: App bot logins end in "[bot]", which curl would
    # otherwise read as a URL glob.
    actor="&actor=$(printf '%s' "${INPUT_GITHUB_USER}" | jq -sRr @uri)"
  fi

  query="event=workflow_dispatch&created=>=$since&branch=${ref}${actor}&per_page=100"

  echo "Getting workflow runs using query: ${query}" >&2

  api "workflows/${INPUT_WORKFLOW_FILE_NAME}/runs?${query}" |
  jq -r '.workflow_runs[].id' |
  sort # Sort to ensure repeatable order, and lexicographically for compatibility with join
}

trigger_workflow() {
  START_TIME=$(date +%s)
  SINCE=$(date -u -Iseconds -d "@$((START_TIME - 120))") # Two minutes ago, to overcome clock skew

  OLD_RUNS=$(get_workflow_runs "$SINCE" "$ref")

  echo >&2 "Triggering workflow:"
  echo >&2 "  workflows/${INPUT_WORKFLOW_FILE_NAME}/dispatches"
  echo >&2 "  {\"ref\":\"${ref}\",\"inputs\":${client_payload}}"

  api "workflows/${INPUT_WORKFLOW_FILE_NAME}/dispatches" \
    --data "{\"ref\":\"${ref}\",\"inputs\":${client_payload}}"

  NEW_RUNS=$OLD_RUNS
  while [ "$NEW_RUNS" = "$OLD_RUNS" ]
  do
    lets_wait
    NEW_RUNS=$(get_workflow_runs "$SINCE" "$ref")
  done

  # Return new run ids
  join -v2 <(echo "$OLD_RUNS") <(echo "$NEW_RUNS")
}

wait_for_workflow_to_finish() {
  last_workflow_id=${1:?}
  last_workflow_url="${GITHUB_SERVER_URL}/${INPUT_OWNER}/${INPUT_REPO}/actions/runs/${last_workflow_id}"

  echo "Waiting for workflow to finish:"
  echo "workflow id: [${last_workflow_id}]"
  echo "workflow logs: ${last_workflow_url}"
  echo "workflow_id=${last_workflow_id}" >> "${GITHUB_OUTPUT}"
  echo "workflow_url=${last_workflow_url}" >> "${GITHUB_OUTPUT}"
  echo ""

  if [ "${summarize}" = true ]
  then
    # shellcheck disable=SC2129
    echo "| | |" >> "${GITHUB_STEP_SUMMARY}"
    echo "| --- | --- |" >> "${GITHUB_STEP_SUMMARY}"
    echo "| Workflow URL | <${last_workflow_url}> |" >> "${GITHUB_STEP_SUMMARY}"
    echo "| Workflow ID | ${last_workflow_id} |" >> "${GITHUB_STEP_SUMMARY}"
    echo "| | |" >> "${GITHUB_STEP_SUMMARY}"
  fi

  conclusion=null
  status=

  while [[ "${conclusion}" == "null" && "${status}" != "completed" ]]
  do
    lets_wait

    workflow=$(api "runs/$last_workflow_id")
    conclusion=$(echo "${workflow}" | jq -r '.conclusion')
    status=$(echo "${workflow}" | jq -r '.status')

    echo "Checking conclusion [${conclusion}]"
    echo "Checking status [${status}]"
    echo "Workflow logs: ${last_workflow_url}"
    echo "conclusion=${conclusion}" >> "${GITHUB_OUTPUT}"
  done

  if [[ "${conclusion}" == "success" && "${status}" == "completed" ]]
  then
    echo "Workflow succeeded."
  else
    # Alternative "failure"
    echo "Conclusion is not 'success', it's [${conclusion}]."

    if [ "${propagate_failure}" = true ]
    then
      echo "Propagating failure to upstream job"
      exit 1
    fi
  fi
}

main() {
  validate_args
  setup_auth

  if [ "${trigger_workflow}" = true ]
  then
    run_ids=$(trigger_workflow)
  else
    echo "Skipping triggering the workflow."
  fi

  if [ "${wait_workflow}" = true ]
  then
    for run_id in $run_ids
    do
      wait_for_workflow_to_finish "$run_id"
    done
  else
    echo "Skipping waiting for workflow."
  fi
}

# Tests source this file to call its functions without running the action.
if [ "${TRIGGER_WORKFLOW_AND_WAIT_SOURCE_ONLY:-}" != true ]
then
  main
fi
