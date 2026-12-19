#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

# Start the read-only escrow proxy for one snapshot and point pixi and uv at it. Shared by the package-escrow-proxy
# action and release-candidate-dependencies. Inputs arrive as BUCKET, REGION, SNAPSHOT and CHANNELS; nothing is guessed.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for required in BUCKET REGION SNAPSHOT; do
  if [[ -z "${!required:-}" ]]; then
    echo "package-escrow-proxy: ${required} is required (bucket, region and snapshot are set together or not at all)" >&2
    exit 1
  fi
done
if ! command -v python3 >/dev/null; then
  echo "package-escrow-proxy needs python3 on the runner" >&2
  exit 1
fi
# shellcheck disable=SC2153  # CHANNELS is the action input, deliberately not the array below
read -r -a channels <<< "${CHANNELS}"
if [[ ${#channels[@]} -eq 0 ]]; then
  echo "package-escrow-proxy needs at least one conda channel" >&2
  exit 1
fi
for channel in "${channels[@]}"; do
  if [[ ! "${channel}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$ ]]; then
    echo "package-escrow-proxy: ${channel@Q} is not a conda channel name" >&2
    exit 1
  fi
done
# The proxy trusts exactly one CA bundle for S3. SSL_CERT_FILE names it when set; otherwise it is the OS bundle (RHEL
# and Rocky, then Debian and Ubuntu). The interpreter's own default is not used: on the Rocky ci-wheel image, Python
# links an OpenSSL built with --openssldir=/etc/ssl, which holds no certificates there.
if [[ -n "${SSL_CERT_FILE+set}" ]]; then
  if [[ -z "${SSL_CERT_FILE}" || ! -f "${SSL_CERT_FILE}" || ! -r "${SSL_CERT_FILE}" ]]; then
    echo "package-escrow-proxy: SSL_CERT_FILE ${SSL_CERT_FILE@Q} is not a readable file" >&2
    exit 1
  fi
  ca_bundle="${SSL_CERT_FILE}"
else
  ca_bundle=""
  for candidate in /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/certs/ca-certificates.crt; do
    if [[ -f "${candidate}" && -r "${candidate}" ]]; then
      ca_bundle="${candidate}"
      break
    fi
  done
  if [[ -z "${ca_bundle}" ]]; then
    echo "package-escrow-proxy: no CA bundle at /etc/pki/tls/certs/ca-bundle.crt or /etc/ssl/certs/ca-certificates.crt; set SSL_CERT_FILE" >&2
    exit 1
  fi
fi
workdir="${RUNNER_TEMP:?}/package-escrow"
rm -rf "${workdir}"
mkdir -p "${workdir}/pixi-home"
# The proxy validates bucket, region and snapshot, reads the job's AWS credentials from the environment, and
# checks that the snapshot is readable before it writes the port file.
nohup python3 "${here}/escrow_proxy.py" \
  --bucket "${BUCKET}" --region "${REGION}" --snapshot "${SNAPSHOT}" --ca-bundle "${ca_bundle}" \
  --port-file "${workdir}/port" --request-log "${workdir}/requests.log" > "${workdir}/proxy.log" 2>&1 &
pid=$!
for _ in $(seq 1 150); do
  [[ -s "${workdir}/port" ]] && break
  if ! kill -0 "${pid}" 2>/dev/null; then
    echo "the escrow proxy exited before it was ready:" >&2
    cat "${workdir}/proxy.log" >&2
    exit 1
  fi
  sleep 0.2
done
if [[ ! -s "${workdir}/port" ]]; then
  echo "the escrow proxy did not become ready in 30 s:" >&2
  cat "${workdir}/proxy.log" >&2
  kill "${pid}" 2>/dev/null || true
  exit 1
fi
url="http://127.0.0.1:$(< "${workdir}/port")"
{
  echo "[mirrors]"
  for channel in "${channels[@]}"; do
    printf '"https://conda.anaconda.org/%s" = ["%s/conda/%s/%s"]\n' "${channel}" "${url}" "${SNAPSHOT}" "${channel}"
  done
} > "${workdir}/pixi-home/config.toml"
{
  printf 'url=%s\n' "${url}"
  printf 'conda-url=%s/conda/%s\n' "${url}" "${SNAPSHOT}"
  printf 'pypi-index=%s/pypi/%s/simple\n' "${url}" "${SNAPSHOT}"
} >> "${GITHUB_OUTPUT}"
# Later steps: pixi reads its mirrors from PIXI_HOME/config.toml (a failed mirror is an error, not a fallback
# to conda.anaconda.org); uv and pip read one index, and any extra index is cleared so nothing else is tried.
{
  printf 'PIXI_HOME=%s\n' "${workdir}/pixi-home"
  # rattler-build does not read PIXI_HOME: the candidate rattler-build wrapper passes this file as --config-file and
  # refuses a remote channel that is not one of these.
  printf 'PACKAGE_ESCROW_RATTLER_CONFIG=%s\n' "${workdir}/pixi-home/config.toml"
  printf 'PACKAGE_ESCROW_CONDA_CHANNELS=%s\n' "${channels[*]}"
  # The report action (package-escrow-proxy/report) reads these to summarize what the job took from the escrow.
  printf 'PACKAGE_ESCROW_REQUEST_LOG=%s\n' "${workdir}/requests.log"
  printf 'PACKAGE_ESCROW_SNAPSHOT=%s\n' "${SNAPSHOT}"
  printf 'UV_DEFAULT_INDEX=%s/pypi/%s/simple\n' "${url}" "${SNAPSHOT}"
  printf 'PIP_INDEX_URL=%s/pypi/%s/simple\n' "${url}" "${SNAPSHOT}"
  printf 'UV_EXTRA_INDEX_URL=\n'
  printf 'PIP_EXTRA_INDEX_URL=\n'
  printf 'NO_PROXY=127.0.0.1,%s\n' "${NO_PROXY:-}"
  printf 'no_proxy=127.0.0.1,%s\n' "${no_proxy:-}"
} >> "${GITHUB_ENV}"
echo "escrow proxy for snapshot ${SNAPSHOT} is serving at ${url} (pid ${pid})"
