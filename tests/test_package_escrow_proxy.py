# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""The escrow proxy: S3 request signing, the path allowlist, and serving a snapshot without boto3."""

import importlib.util
import json
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1] / "package-escrow-proxy"
SPEC = importlib.util.spec_from_file_location("escrow_proxy", ROOT / "escrow_proxy.py")
assert SPEC is not None and SPEC.loader is not None
proxy = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = proxy  # dataclasses look the module up by name
SPEC.loader.exec_module(proxy)

SNAP = "a" * 64
BUCKET = "rapids-release-package-escrow"
CREDENTIALS = proxy.Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "SESSIONTOKEN")
FROZEN = "20261209T120000Z"


# ----- signing: expected values come from botocore's S3SigV4Auth for the same request -------------------------------


@pytest.mark.parametrize(
    ("method", "key", "token", "byte_range", "signed", "signature"),
    [
        (
            "GET",
            "index/abc/snapshot.json",
            "SESSIONTOKEN",
            "bytes=0-9",
            "host;range;x-amz-content-sha256;x-amz-date;x-amz-security-token",
            "2c0a79b35a54f84073ba11750a5d9f20bea2d4d901c6606390e5447fc703a091",
        ),
        (
            "HEAD",
            "index/abc/snapshot.json",
            None,
            None,
            "host;x-amz-content-sha256;x-amz-date",
            "8bb845afba15a71b66ce83f98f8c1977d510a8130d354883e344f6d672f5fd85",
        ),
        (
            "GET",
            "pypi/ab/abcd/pkg-1.0+cu12-py3-none-any.whl",
            "SESSIONTOKEN",
            None,
            "host;x-amz-content-sha256;x-amz-date;x-amz-security-token",
            "f82092e0f5be656451f02c2c99a56ecbd35cf192e7b96f26729141574f2c6bfb",
        ),
    ],
)
def test_signature_matches_botocore_s3_sigv4(method, key, token, byte_range, signed, signature):
    credentials = proxy.Credentials("AKIDEXAMPLE", CREDENTIALS.secret_key, token)
    headers = proxy.sign_request(
        method,
        "bkt.s3.us-east-2.amazonaws.com",
        "/" + proxy.encode_key(key),
        credentials,
        "us-east-2",
        FROZEN,
        byte_range,
    )
    authorization = headers["Authorization"]
    assert f"SignedHeaders={signed}, Signature={signature}" in authorization
    assert authorization.startswith(f"AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/{FROZEN[:8]}/us-east-2/s3/aws4_request")
    assert headers["x-amz-date"] == FROZEN


def test_credentials_come_from_the_environment_and_a_missing_key_is_an_error():
    env = {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "b", "AWS_SESSION_TOKEN": "c"}
    assert proxy.credentials_from_environment(env) == proxy.Credentials("a", "b", "c")
    assert proxy.credentials_from_environment({"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "b"}).token is None
    with pytest.raises(SystemExit, match="AWS_SECRET_ACCESS_KEY"):
        proxy.credentials_from_environment({"AWS_ACCESS_KEY_ID": "a"})


# ----- the path allowlist: the same cases as release-scripts tests/test_escrow_index.py ------------------------------


@pytest.mark.parametrize(
    ("path", "key"),
    [
        (f"/conda/{SNAP}/conda-forge/linux-64/repodata.json", f"index/{SNAP}/conda/conda-forge/linux-64/repodata.json"),
        (f"/conda/{SNAP}/conda-forge/linux-64/zlib-1.conda", "conda/conda-forge/linux-64/zlib-1.conda"),
        (f"/conda/{SNAP}/conda-forge/label/x/noarch/a-1.tar.bz2", "conda/conda-forge/label/x/noarch/a-1.tar.bz2"),
        (f"/pypi/{SNAP}/simple/", f"index/{SNAP}/pypi/simple/index.html"),
        (f"/pypi/{SNAP}/simple/my-pkg/", f"index/{SNAP}/pypi/simple/my-pkg/index.html"),
        (f"/pypi/{SNAP}/files/ab/{'ab' * 32}/x.whl", f"pypi/ab/{'ab' * 32}/x.whl"),
        (f"/pypi/{SNAP}/files/ab/{'ab' * 32}/x-1.0%2Bcu12.whl", f"pypi/ab/{'ab' * 32}/x-1.0+cu12.whl"),
    ],
)
def test_map_path_maps_request_paths_to_bucket_keys(path, key):
    assert proxy.map_path(path) == key


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/conda/short/conda-forge/linux-64/x.conda",
        f"/conda/{SNAP}/conda-forge/x.conda",
        f"/conda/{SNAP}/../manifests/x.json",
        f"/conda/{SNAP}/conda-forge/linux-64/%2e%2e/x.conda",
        f"/pypi/{SNAP}/files/zz/zz/x.whl",
        f"/pypi/{SNAP}/files/ab/{'ab' * 32}/x.whl/../../y",
        f"/manifests/{SNAP}.json",
        f"/pypi/{SNAP}/simple/a/b/c/",
    ],
)
def test_map_path_refuses_every_other_path(path):
    assert proxy.map_path(path) is None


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


ENVIRONMENT = {
    "AWS_ACCESS_KEY_ID": "AKIDEXAMPLE",
    "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
    "AWS_SESSION_TOKEN": "SESSIONTOKEN",
}


@pytest.fixture
def served(fake_s3, tmp_path):
    port_file = tmp_path / "port"
    process = subprocess.Popen(
        [
            sys.executable,
            str(ROOT / "escrow_proxy.py"),
            "--bucket",
            BUCKET,
            "--region",
            "us-east-2",
            "--snapshot",
            SNAP,
            "--endpoint-url",
            fake_s3,
            "--port-file",
            str(port_file),
        ],
        env=ENVIRONMENT,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 20
    while not port_file.exists() and time.monotonic() < deadline and process.poll() is None:
        time.sleep(0.05)
    assert port_file.exists(), process.stderr.read() if process.poll() is not None else "proxy did not start"
    yield f"http://127.0.0.1:{port_file.read_text().strip()}"
    process.terminate()
    process.wait(timeout=10)


def get(url, headers=None):
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}))  # noqa: S310


def test_proxy_serves_a_snapshot_object_with_signed_requests(served):
    assert get(f"{served}/pypi/{SNAP}/simple/").read() == b"<html></html>"
    method, key, authorization, _range, token = FakeS3Handler.seen[-1]
    assert (method, key) == ("GET", f"index/{SNAP}/pypi/simple/index.html")
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date;x-amz-security-token" in authorization
    assert token == "SESSIONTOKEN"


def test_proxy_passes_range_requests_through_and_answers_206(served):
    response = get(f"{served}/conda/{SNAP}/conda-forge/linux-64/zlib-1.conda", {"Range": "bytes=2-5"})
    assert response.status == 206 and response.read() == b"2345"
    assert FakeS3Handler.seen[-1][3] == "bytes=2-5"


def test_proxy_answers_head_without_a_body(served):
    request = urllib.request.Request(f"{served}/conda/{SNAP}/conda-forge/linux-64/zlib-1.conda", method="HEAD")  # noqa: S310
    response = urllib.request.urlopen(request)  # noqa: S310
    assert response.headers["Content-Length"] == "10" and response.read() == b""


def test_proxy_404s_a_missing_object_and_never_asks_s3_about_unmapped_paths(served):
    with pytest.raises(urllib.error.HTTPError) as missing:
        get(f"{served}/conda/{SNAP}/conda-forge/linux-64/absent-1.conda")
    assert missing.value.code == 404
    before = len(FakeS3Handler.seen)
    with pytest.raises(urllib.error.HTTPError) as refused:
        get(f"{served}/manifests/secret.json")
    assert refused.value.code == 404 and len(FakeS3Handler.seen) == before


def test_proxy_reports_an_s3_denial_as_502_not_as_a_missing_package(served):
    FakeS3Handler.deny.add("conda/conda-forge/linux-64/zlib-1.conda")
    with pytest.raises(urllib.error.HTTPError) as denied:
        get(f"{served}/conda/{SNAP}/conda-forge/linux-64/zlib-1.conda")
    assert denied.value.code == 502


def test_proxy_is_read_only(served):
    request = urllib.request.Request(f"{served}/pypi/{SNAP}/simple/", data=b"x", method="PUT")  # noqa: S310
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(request)  # noqa: S310
    assert error.value.code in {405, 501}


def run_proxy(args, env, tmp_path):
    return subprocess.run(
        [sys.executable, str(ROOT / "escrow_proxy.py"), *args, "--port-file", str(tmp_path / "port")],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_startup_fails_loudly_when_the_snapshot_is_not_in_the_bucket(fake_s3, tmp_path):
    other = "b" * 64
    result = run_proxy(
        ["--bucket", BUCKET, "--region", "us-east-2", "--snapshot", other, "--endpoint-url", fake_s3],
        ENVIRONMENT,
        tmp_path,
    )
    assert result.returncode != 0 and other in result.stderr
    assert not (tmp_path / "port").exists(), "a proxy that cannot see its snapshot must not start listening"


def test_startup_fails_without_credentials_and_without_touching_s3(fake_s3, tmp_path):
    result = run_proxy(
        ["--bucket", BUCKET, "--region", "us-east-2", "--snapshot", SNAP, "--endpoint-url", fake_s3], {}, tmp_path
    )
    assert result.returncode != 0 and "AWS_ACCESS_KEY_ID" in result.stderr
    assert FakeS3Handler.seen == []


@pytest.mark.parametrize("snapshot", ["", "abc", "A" * 64, "../" + "a" * 61])
def test_startup_refuses_a_malformed_snapshot_id(fake_s3, tmp_path, snapshot):
    result = run_proxy(
        ["--bucket", BUCKET, "--region", "us-east-2", "--snapshot", snapshot, "--endpoint-url", fake_s3],
        ENVIRONMENT,
        tmp_path,
    )
    assert result.returncode != 0 and "snapshot" in result.stderr


# ----- the action file ------------------------------------------------------------------------------------------------


def test_action_has_no_default_for_bucket_region_or_snapshot_and_uses_no_secrets():
    text = (ROOT / "action.yml").read_text()
    for name in ("bucket", "region", "snapshot"):
        block = re.split(r"\n  (?=[^ ])", text.split(f"\n  {name}:\n", 1)[1], maxsplit=1)[0]
        assert "required: true" in block and "default:" not in block, f"{name} must be required with no default"
    assert "secrets." not in text
    assert json.dumps(text).count("conda.anaconda.org") >= 1  # the pixi mirror is keyed on the real channel host


# ----- start.sh (shared by the action and release-candidate-dependencies), run against the fake S3 -----


def run_action(tmp_path, fake_s3, *, snapshot=SNAP, channels="conda-forge", extra_env=None):
    shim = tmp_path / "bin"
    shim.mkdir(exist_ok=True)
    real = sys.executable
    # The action cannot take a test endpoint, so a python3 shim adds one when it launches the proxy.
    (shim / "python3").write_text(
        "#!/bin/bash\n"
        f'if [[ "$1" == *escrow_proxy.py ]]; then exec {real} "$@" --endpoint-url {fake_s3}; fi\n'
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


def test_action_script_starts_the_proxy_and_configures_pixi_and_uv(tmp_path, fake_s3):
    result, outputs, github_env, runner_temp = run_action(tmp_path, fake_s3, channels="conda-forge rapidsai")
    try:
        assert result.returncode == 0, result.stderr
        values = dict(line.split("=", 1) for line in outputs.read_text().splitlines())
        url = values["url"]
        assert values["conda-url"] == f"{url}/conda/{SNAP}" and values["pypi-index"] == f"{url}/pypi/{SNAP}/simple"
        config = (runner_temp / "package-escrow/pixi-home/config.toml").read_text()
        assert f'"https://conda.anaconda.org/conda-forge" = ["{url}/conda/{SNAP}/conda-forge"]' in config
        assert f'"https://conda.anaconda.org/rapidsai" = ["{url}/conda/{SNAP}/rapidsai"]' in config
        exported = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
        assert exported["UV_DEFAULT_INDEX"] == values["pypi-index"] == exported["PIP_INDEX_URL"]
        assert exported["PIXI_HOME"] == str(runner_temp / "package-escrow/pixi-home")
        assert exported["UV_EXTRA_INDEX_URL"] == "" and exported["PIP_EXTRA_INDEX_URL"] == ""
        assert get(f"{url}/pypi/{SNAP}/simple/").read() == b"<html></html>"
    finally:
        stop_proxy(result)


def test_action_script_fails_with_the_proxy_log_when_the_snapshot_is_not_readable(tmp_path, fake_s3):
    result, outputs, github_env, _runner_temp = run_action(tmp_path, fake_s3, snapshot="b" * 64)
    assert result.returncode != 0
    assert "exited before it was ready" in result.stderr and "b" * 64 in result.stderr
    assert outputs.read_text() == "" and github_env.read_text() == "", "a failed start must configure nothing"


@pytest.mark.parametrize("channels", ["", "conda-forge ../x", "a;b", "-bad"])
def test_action_script_refuses_a_malformed_channel_before_starting_anything(tmp_path, fake_s3, channels):
    result, _outputs, _github_env, runner_temp = run_action(tmp_path, fake_s3, channels=channels)
    assert result.returncode != 0
    assert not (runner_temp / "package-escrow").exists()
    assert FakeS3Handler.seen == []


@pytest.mark.parametrize("missing", ["BUCKET", "REGION", "SNAPSHOT"])
def test_start_script_requires_bucket_region_and_snapshot_together(tmp_path, fake_s3, missing):
    result, outputs, github_env, runner_temp = run_action(tmp_path, fake_s3, extra_env={missing: ""})
    assert result.returncode != 0 and missing.lower() in result.stderr.lower()
    assert outputs.read_text() == "" and github_env.read_text() == ""
    assert not (runner_temp / "package-escrow").exists() and FakeS3Handler.seen == []


def test_action_runs_the_shared_start_script():
    text = (ROOT / "action.yml").read_text()
    assert '"${ACTION_PATH}/start.sh"' in text and "nohup" not in text
