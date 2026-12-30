# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""The escrow proxy: S3 request signing, the path allowlist, and serving a snapshot without boto3."""

import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1] / "package-escrow-proxy"
SPEC = importlib.util.spec_from_file_location("escrow_proxy", ROOT / "escrow_proxy.py")
assert SPEC is not None and SPEC.loader is not None
proxy = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = proxy  # dataclasses look the module up by name
SPEC.loader.exec_module(proxy)

SNAP = "a" * 64
BUCKET = "rapids-release-package-escrow"


# ----- serving: a fake S3 that checks the request is signed ----------------------------------------------------------


class FakeS3Handler(BaseHTTPRequestHandler):
    objects: dict = {}
    seen: list = []
    deny: set = set()

    def log_message(self, *args):
        return

    def _answer(self, send_body):
        authorization = self.headers.get("Authorization", "")
        key = self.path.removeprefix(f"/{BUCKET}/")
        self.seen.append(
            (self.command, key, authorization, self.headers.get("Range"), self.headers.get("x-amz-security-token"))
        )
        if not authorization.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/"):
            self.send_error(403)
            return
        if key in self.deny:
            self.send_error(403)
            return
        body = self.objects.get(key)
        if body is None:
            self.send_error(404)
            return
        byte_range = self.headers.get("Range")
        if byte_range:
            first, _, last = byte_range.removeprefix("bytes=").partition("-")
            end = int(last) if last else len(body) - 1
            part = body[int(first) : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {first}-{int(first) + len(part) - 1}/{len(body)}")
        else:
            part = body
            self.send_response(200)
        self.send_header("Content-Length", str(len(part)))
        self.end_headers()
        if send_body:
            self.wfile.write(part)

    def do_GET(self):
        self._answer(True)

    def do_HEAD(self):
        self._answer(False)


@pytest.fixture
def fake_s3():
    FakeS3Handler.objects = {
        f"index/{SNAP}/snapshot.json": b"{}",
        f"index/{SNAP}/pypi/simple/index.html": b"<html></html>",
        "conda/conda-forge/linux-64/zlib-1.conda": b"0123456789",
        "manifests/secret.json": b"secret",
    }
    FakeS3Handler.seen = []
    FakeS3Handler.deny = set()
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeS3Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _make_ca(directory: Path, name: str) -> tuple[Path, Path]:
    key, cert = directory / f"{name}.key", directory / f"{name}.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={name}",
         "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
         "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )  # fmt: skip
    return key, cert


@pytest.fixture(scope="session")
def test_ca(tmp_path_factory):
    """A throwaway CA, a server certificate it signs for 127.0.0.1, and an unrelated CA that did not sign it."""
    directory = tmp_path_factory.mktemp("ca")
    ca_key, ca_cert = _make_ca(directory, "escrow-test-ca")
    _other_key, other_cert = _make_ca(directory, "unrelated-ca")
    server_key, server_cert = directory / "server.key", directory / "server.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=127.0.0.1",
         "-CA", str(ca_cert), "-CAkey", str(ca_key), "-addext", "subjectAltName=IP:127.0.0.1",
         "-addext", "basicConstraints=critical,CA:FALSE", "-addext", "extendedKeyUsage=serverAuth",
         "-keyout", str(server_key), "-out", str(server_cert)],
        check=True, capture_output=True,
    )  # fmt: skip
    return {"ca": ca_cert, "other": other_cert, "server_cert": server_cert, "server_key": server_key}


ENVIRONMENT = {
    "AWS_ACCESS_KEY_ID": "AKIDEXAMPLE",
    "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
    "AWS_SESSION_TOKEN": "SESSIONTOKEN",
}


# ----- start.sh (shared by the action and release-candidate-dependencies), run against the fake S3 -----


def run_action(tmp_path, fake_s3, ssl_cert_file, *, snapshot=SNAP, channels="conda-forge", extra_env=None):
    shim = tmp_path / "bin"
    shim.mkdir(exist_ok=True)
    real = sys.executable
    # The action cannot take a test endpoint, so a python3 shim adds one when it launches the proxy, and records the
    # arguments start.sh gave it.
    (shim / "python3").write_text(
        "#!/bin/bash\n"
        f'if [[ "$1" == *escrow_proxy.py ]]; then printf "%s\\n" "$@" > {tmp_path}/proxy-args; '
        f'exec {real} "$@" --endpoint-url {fake_s3}; fi\n'
        f'exec {real} "$@"\n'
    )
    (shim / "python3").chmod(0o755)
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir(exist_ok=True)
    outputs, github_env = tmp_path / "output", tmp_path / "env"
    outputs.write_text("")
    github_env.write_text("")
    env = {
        "PATH": f"{shim}:/usr/bin:/bin",
        "ACTION_PATH": str(ROOT),
        "BUCKET": BUCKET,
        "REGION": "us-east-2",
        "SNAPSHOT": snapshot,
        "CHANNELS": channels,
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_OUTPUT": str(outputs),
        "GITHUB_ENV": str(github_env),
        **ENVIRONMENT,
        **({} if ssl_cert_file is None else {"SSL_CERT_FILE": str(ssl_cert_file)}),
        **(extra_env or {}),
    }
    result = subprocess.run(
        ["bash", str(ROOT / "start.sh")], env=env, capture_output=True, text=True, timeout=90, check=False
    )
    return result, outputs, github_env, runner_temp


def stop_proxy(result):
    match = re.search(r"\(pid (\d+)\)", result.stdout)
    if match:
        subprocess.run(["kill", match.group(1)], check=False)


# ----- request log and report: a build row shows what it took from the escrow ---------------------------------------

REPORT = ROOT / "report.py"


ROW_ENV = {
    "RELEASE_CANDIDATE_JOB": "ucxx--conda-cpp-build",
    "RELEASE_CANDIDATE_ARTIFACT_FAMILY": "conda",
    "RELEASE_CANDIDATE_MATRIX_CUDA_VERSION": "12.9.2",
    "RELEASE_CANDIDATE_MATRIX_PYTHON_VERSION": "3.12",
    "RELEASE_CANDIDATE_MATRIX_ARCH": "amd64",
    "RELEASE_CANDIDATE_IMAGE_ROW": "",
    "GITHUB_JOB": "build",
    "GITHUB_RUN_ATTEMPT": "2",
}


def run_report(tmp_path, lines, *, snapshot=SNAP, write_log=True, env=None):
    log, record = tmp_path / "requests.log", tmp_path / "record" / "report.json"
    if write_log:
        log.write_text("".join(json.dumps(line) + "\n" for line in lines))
    result = subprocess.run(
        [sys.executable, str(REPORT), "--log", str(log), "--snapshot", snapshot, "--record", str(record)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={"PATH": os.environ["PATH"], **ROW_ENV, **(env or {})},
    )
    return result, (json.loads(record.read_text()) if record.is_file() else None)


def request(kind, status, path, size=0, method="GET"):
    return {"method": method, "path": path, "kind": kind, "status": status, "bytes": size}


def test_a_row_records_what_the_escrow_served_and_refused_without_annotating_the_run(tmp_path):
    zlib = f"/conda/{SNAP}/conda-forge/linux-64/zlib-1.conda"
    absent = f"/conda/{SNAP}/conda-forge/linux-64/absent-1.0-h0_0.conda"
    wheel = f"/pypi/{SNAP}/files/ab/{'ab' * 32}/pkg-1.0-py3-none-any.whl"
    lines = [
        request("conda-index", 200, f"/conda/{SNAP}/conda-forge/linux-64/repodata.json", 100),
        request("conda-package", 200, zlib, 10),
        request("conda-package", 206, zlib, 4),
        request("conda-package", 404, absent),
        request("pypi-index", 200, f"/pypi/{SNAP}/simple/pkg/", 50),
        request("pypi-file", 200, wheel, 1000),
        request("pypi-file", 200, wheel, 0, method="HEAD"),
        request("pypi-index", 404, f"/pypi/{SNAP}/simple/librmm-cu12/"),
        request("conda-package", 502, zlib),
    ]

    result, record = run_report(tmp_path, lines)

    assert result.returncode == 0, result.stderr
    assert "::" not in result.stdout, "a row adds no annotation; the run's aggregate does"
    assert record == {
        "schema_version": 1,
        "snapshot": SNAP,
        "attempt": 2,
        "row": {
            "job": "ucxx--conda-cpp-build",
            "family": "conda",
            "cuda": "12.9.2",
            "python": "3.12",
            "arch": "amd64",
            "image": "",
        },
        "served": {"conda_packages": 1, "pypi_files": 1, "index_pages": 2, "bytes": 1164},
        "refused": [
            {"kind": "conda-package", "path": absent},
            {"kind": "pypi-index", "path": f"/pypi/{SNAP}/simple/librmm-cu12/"},
        ],
        "errors": 1,
    }


@pytest.mark.parametrize("variable", ["RELEASE_CANDIDATE_JOB", "RELEASE_CANDIDATE_ARTIFACT_FAMILY"])
def test_a_row_that_does_not_say_which_row_it_is_writes_no_record(tmp_path, variable):
    # Release run 50582001203: no workflow set the row, so all 208 records were "build" with an empty matrix, and the
    # aggregate kept one of them. A reusable workflow's GITHUB_JOB names its job in that file, never the release row.
    result, record = run_report(tmp_path, [], env={variable: ""})
    assert result.returncode != 0
    assert variable in result.stdout + result.stderr and record is None


def test_report_fails_when_the_proxy_left_no_log(tmp_path):
    result, record = run_report(tmp_path, [], write_log=False)
    assert result.returncode != 0
    assert "no request log" in result.stdout + result.stderr and record is None


def test_report_refuses_a_malformed_log_line(tmp_path):
    (tmp_path / "requests.log").write_text("not json\n")
    result, record = run_report(tmp_path, [], write_log=False)
    assert result.returncode != 0 and "requests.log line 1" in result.stdout + result.stderr and record is None


def record(
    job, family, *, conda=0, pypi=0, refused=(), errors=0, attempt=1, snapshot=SNAP, cuda="12.9.2", arch="amd64"
):
    return {
        "schema_version": 1,
        "snapshot": snapshot,
        "attempt": attempt,
        "row": {"job": job, "family": family, "cuda": cuda, "python": "3.12", "arch": arch, "image": ""},
        "served": {"conda_packages": conda, "pypi_files": pypi, "index_pages": 1, "bytes": 1},
        "refused": [{"kind": kind, "path": path} for kind, path in refused],
        "errors": errors,
    }


def test_start_script_hands_the_report_its_log_and_snapshot(tmp_path, fake_s3, test_ca):
    result, _outputs, github_env, runner_temp = run_action(tmp_path, fake_s3, test_ca["ca"])
    try:
        assert result.returncode == 0, result.stderr
        exported = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
        assert exported["PACKAGE_ESCROW_REQUEST_LOG"] == str(runner_temp / "package-escrow/requests.log")
        assert exported["PACKAGE_ESCROW_SNAPSHOT"] == SNAP
    finally:
        stop_proxy(result)


def test_report_action_records_and_uploads_only_when_the_proxy_started():
    action = yaml.safe_load((ROOT / "report" / "action.yml").read_text())
    steps = action["runs"]["steps"]
    assert all(step.get("if", "").startswith("env.PACKAGE_ESCROW_REQUEST_LOG != ''") for step in steps)
    record, upload = steps
    assert '--record "${RUNNER_TEMP}/package-escrow/report/report.json"' in record["run"]
    inputs = action["inputs"]
    assert inputs["job"]["required"] is True and inputs["artifact-family"]["required"] is True
    assert {name for name, spec in inputs.items() if not spec.get("required")} == {
        "cuda-version",
        "python-version",
        "arch",
        "image",
    }
    for name, variable in {
        "job": "RELEASE_CANDIDATE_JOB",
        "artifact-family": "RELEASE_CANDIDATE_ARTIFACT_FAMILY",
        "cuda-version": "RELEASE_CANDIDATE_MATRIX_CUDA_VERSION",
        "python-version": "RELEASE_CANDIDATE_MATRIX_PYTHON_VERSION",
        "arch": "RELEASE_CANDIDATE_MATRIX_ARCH",
        "image": "RELEASE_CANDIDATE_IMAGE_ROW",
    }.items():
        assert record["env"][variable] == f"${{{{ inputs.{name} }}}}"
    assert "GITHUB_STEP_SUMMARY" not in record["run"]
    assert upload["uses"] == "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
    assert upload["with"]["name"] == "${{ steps.record.outputs.artifact }}"
    assert upload["with"]["if-no-files-found"] == "error"
