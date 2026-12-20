# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""The escrow proxy: S3 request signing, the path allowlist, and serving a snapshot without boto3."""

import fnmatch
import importlib.util
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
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
        # conda-forge names can start with an underscore; every build environment needs _openmp_mutex.
        (
            f"/conda/{SNAP}/conda-forge/linux-64/_openmp_mutex-4.5-20_gnu.conda",
            "conda/conda-forge/linux-64/_openmp_mutex-4.5-20_gnu.conda",
        ),
        (
            f"/conda/{SNAP}/conda-forge/noarch/_python_abi3_support-1.0-hd8ed1ab_3.conda",
            "conda/conda-forge/noarch/_python_abi3_support-1.0-hd8ed1ab_3.conda",
        ),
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
        f"/conda/{SNAP}/conda-forge/linux-64/.hidden.conda",
        f"/conda/{SNAP}/conda-forge/linux-64/_/../x.conda",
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


@pytest.fixture
def https_s3(fake_s3, test_ca):
    """The same fake S3 behind TLS, with a certificate that only the test CA vouches for."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeS3Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(test_ca["server_cert"], test_ca["server_key"])
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


ENVIRONMENT = {
    "AWS_ACCESS_KEY_ID": "AKIDEXAMPLE",
    "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
    "AWS_SESSION_TOKEN": "SESSIONTOKEN",
}


@pytest.fixture
def served(fake_s3, test_ca, tmp_path):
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
            "--ca-bundle",
            str(test_ca["ca"]),
            "--port-file",
            str(port_file),
            "--request-log",
            str(tmp_path / "requests.log"),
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


def run_proxy(args, env, tmp_path, ca_bundle):
    bundle = [] if ca_bundle is None else ["--ca-bundle", str(ca_bundle)]
    return subprocess.run(
        [
            sys.executable,
            str(ROOT / "escrow_proxy.py"),
            *args,
            *bundle,
            "--port-file",
            str(tmp_path / "port"),
            "--request-log",
            str(tmp_path / "requests.log"),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_startup_fails_loudly_when_the_snapshot_is_not_in_the_bucket(fake_s3, test_ca, tmp_path):
    other = "b" * 64
    result = run_proxy(
        ["--bucket", BUCKET, "--region", "us-east-2", "--snapshot", other, "--endpoint-url", fake_s3],
        ENVIRONMENT,
        tmp_path,
        test_ca["ca"],
    )
    assert result.returncode != 0 and other in result.stderr
    assert not (tmp_path / "port").exists(), "a proxy that cannot see its snapshot must not start listening"


def test_startup_fails_without_credentials_and_without_touching_s3(fake_s3, test_ca, tmp_path):
    result = run_proxy(
        ["--bucket", BUCKET, "--region", "us-east-2", "--snapshot", SNAP, "--endpoint-url", fake_s3],
        {},
        tmp_path,
        test_ca["ca"],
    )
    assert result.returncode != 0 and "AWS_ACCESS_KEY_ID" in result.stderr
    assert FakeS3Handler.seen == []


@pytest.mark.parametrize("snapshot", ["", "abc", "A" * 64, "../" + "a" * 61])
def test_startup_refuses_a_malformed_snapshot_id(fake_s3, test_ca, tmp_path, snapshot):
    result = run_proxy(
        ["--bucket", BUCKET, "--region", "us-east-2", "--snapshot", snapshot, "--endpoint-url", fake_s3],
        ENVIRONMENT,
        tmp_path,
        test_ca["ca"],
    )
    assert result.returncode != 0 and "snapshot" in result.stderr


# ----- TLS: the proxy trusts exactly the CA bundle it is given --------------------------------------------------------
# The Rocky Linux ci-wheel image builds OpenSSL with --openssldir=/etc/ssl, where Rocky keeps no certificates, so a
# default context there trusts nothing and every S3 request failed with CERTIFICATE_VERIFY_FAILED. The bundle is now
# named explicitly, and a missing or wrong one stops the proxy before it serves anything.


def test_startup_reads_s3_over_tls_with_the_ca_bundle_it_is_given(https_s3, test_ca, tmp_path):
    port_file = tmp_path / "port"
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "escrow_proxy.py"), "--bucket", BUCKET, "--region", "us-east-2",
         "--snapshot", SNAP, "--endpoint-url", https_s3, "--ca-bundle", str(test_ca["ca"]),
         "--port-file", str(port_file), "--request-log", str(tmp_path / "requests.log")],
        env=ENVIRONMENT, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 20
        while not port_file.exists() and time.monotonic() < deadline and process.poll() is None:
            time.sleep(0.05)
        assert port_file.exists(), process.stderr.read() if process.poll() is not None else "proxy did not start"
        assert [entry[:2] for entry in FakeS3Handler.seen] == [("HEAD", f"index/{SNAP}/snapshot.json")]
        served_url = f"http://127.0.0.1:{port_file.read_text().strip()}"
        assert get(f"{served_url}/pypi/{SNAP}/simple/").read() == b"<html></html>"
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_startup_fails_when_the_ca_bundle_does_not_vouch_for_s3(https_s3, test_ca, tmp_path):
    result = run_proxy(
        ["--bucket", BUCKET, "--region", "us-east-2", "--snapshot", SNAP, "--endpoint-url", https_s3],
        ENVIRONMENT,
        tmp_path,
        test_ca["other"],
    )
    assert result.returncode != 0 and "CERTIFICATE_VERIFY_FAILED" in result.stderr
    assert not (tmp_path / "port").exists() and FakeS3Handler.seen == []


@pytest.mark.parametrize("bundle", ["missing", "empty", "not-pem", None])
def test_startup_refuses_a_missing_or_unusable_ca_bundle_without_touching_s3(fake_s3, tmp_path, bundle):
    path = None if bundle is None else tmp_path / f"{bundle}.pem"
    if bundle == "empty":
        path.write_text("")
    elif bundle == "not-pem":
        path.write_text("not a certificate\n")
    result = run_proxy(
        ["--bucket", BUCKET, "--region", "us-east-2", "--snapshot", SNAP, "--endpoint-url", fake_s3],
        ENVIRONMENT,
        tmp_path,
        path,
    )
    assert result.returncode != 0 and "ca-bundle" in result.stderr.lower().replace(" ", "-")
    assert not (tmp_path / "port").exists() and FakeS3Handler.seen == []


# ----- the action file ------------------------------------------------------------------------------------------------


def test_action_has_no_default_for_bucket_region_or_snapshot_and_uses_no_secrets():
    text = (ROOT / "action.yml").read_text()
    for name in ("bucket", "region", "snapshot"):
        block = re.split(r"\n  (?=[^ ])", text.split(f"\n  {name}:\n", 1)[1], maxsplit=1)[0]
        assert "required: true" in block and "default:" not in block, f"{name} must be required with no default"
    assert "secrets." not in text
    assert json.dumps(text).count("conda.anaconda.org") >= 1  # the pixi mirror is keyed on the real channel host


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


def test_action_script_starts_the_proxy_and_configures_pixi_and_uv(tmp_path, fake_s3, test_ca):
    result, outputs, github_env, runner_temp = run_action(
        tmp_path, fake_s3, test_ca["ca"], channels="conda-forge rapidsai"
    )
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
        # rattler-build reads no PIXI_HOME config, so the candidate wrapper passes this file as --config-file and
        # refuses any remote channel outside this list.
        assert exported["PACKAGE_ESCROW_RATTLER_CONFIG"] == str(runner_temp / "package-escrow/pixi-home/config.toml")
        assert exported["PACKAGE_ESCROW_CONDA_CHANNELS"] == "conda-forge rapidsai"
        assert exported["UV_EXTRA_INDEX_URL"] == "" and exported["PIP_EXTRA_INDEX_URL"] == ""
        assert get(f"{url}/pypi/{SNAP}/simple/").read() == b"<html></html>"
        arguments = (tmp_path / "proxy-args").read_text().splitlines()
        assert arguments[arguments.index("--ca-bundle") + 1] == str(test_ca["ca"]), "SSL_CERT_FILE names the bundle"
    finally:
        stop_proxy(result)


def test_action_script_fails_with_the_proxy_log_when_the_snapshot_is_not_readable(tmp_path, fake_s3, test_ca):
    result, outputs, github_env, _runner_temp = run_action(tmp_path, fake_s3, test_ca["ca"], snapshot="b" * 64)
    assert result.returncode != 0
    assert "exited before it was ready" in result.stderr and "b" * 64 in result.stderr
    assert outputs.read_text() == "" and github_env.read_text() == "", "a failed start must configure nothing"


@pytest.mark.parametrize("channels", ["", "conda-forge ../x", "a;b", "-bad"])
def test_action_script_refuses_a_malformed_channel_before_starting_anything(tmp_path, fake_s3, test_ca, channels):
    result, _outputs, _github_env, runner_temp = run_action(tmp_path, fake_s3, test_ca["ca"], channels=channels)
    assert result.returncode != 0
    assert not (runner_temp / "package-escrow").exists()
    assert FakeS3Handler.seen == []


@pytest.mark.parametrize("missing", ["BUCKET", "REGION", "SNAPSHOT"])
def test_start_script_requires_bucket_region_and_snapshot_together(tmp_path, fake_s3, test_ca, missing):
    result, outputs, github_env, runner_temp = run_action(tmp_path, fake_s3, test_ca["ca"], extra_env={missing: ""})
    assert result.returncode != 0 and missing.lower() in result.stderr.lower()
    assert outputs.read_text() == "" and github_env.read_text() == ""
    assert not (runner_temp / "package-escrow").exists() and FakeS3Handler.seen == []


@pytest.mark.parametrize("bundle", ["missing", "directory", "blank"])
def test_start_script_refuses_an_ssl_cert_file_it_cannot_read(tmp_path, fake_s3, bundle):
    if bundle == "directory":
        path = tmp_path / "certs"
        path.mkdir()
    else:
        path = "" if bundle == "blank" else tmp_path / "absent.pem"
    result, outputs, github_env, runner_temp = run_action(tmp_path, fake_s3, path)
    assert result.returncode != 0 and "SSL_CERT_FILE" in result.stderr
    assert outputs.read_text() == "" and github_env.read_text() == ""
    assert not (runner_temp / "package-escrow").exists() and FakeS3Handler.seen == []


def test_start_script_uses_the_os_ca_bundle_when_ssl_cert_file_is_unset(tmp_path, fake_s3):
    # Which bundle exists depends on the host; the script must pick the first that does, or name none and stop.
    known = [Path("/etc/pki/tls/certs/ca-bundle.crt"), Path("/etc/ssl/certs/ca-certificates.crt")]
    present = [path for path in known if path.is_file()]
    result, outputs, github_env, _runner_temp = run_action(tmp_path, fake_s3, None)
    try:
        if present:
            assert result.returncode == 0, result.stderr
            arguments = (tmp_path / "proxy-args").read_text().splitlines()
            assert arguments[arguments.index("--ca-bundle") + 1] == str(present[0])
        else:
            assert result.returncode != 0 and "no CA bundle" in result.stderr
            assert outputs.read_text() == "" and github_env.read_text() == "" and FakeS3Handler.seen == []
    finally:
        stop_proxy(result)


def test_action_runs_the_shared_start_script():
    text = (ROOT / "action.yml").read_text()
    assert '"${ACTION_PATH}/start.sh"' in text and "nohup" not in text


# ----- request log and report: a build row shows what it took from the escrow ---------------------------------------

REPORT = ROOT / "report.py"


def logged(tmp_path, count):
    # A served request is logged once its body is sent, which can land just after the client has read it.
    deadline = time.monotonic() + 10
    while True:
        lines = (tmp_path / "requests.log").read_text().splitlines()
        if len(lines) >= count or time.monotonic() > deadline:
            return [json.loads(line) for line in lines]
        time.sleep(0.05)


def test_proxy_logs_every_request_with_its_outcome(served, tmp_path):
    get(f"{served}/pypi/{SNAP}/simple/").read()
    get(f"{served}/conda/{SNAP}/conda-forge/linux-64/zlib-1.conda").read()
    with pytest.raises(urllib.error.HTTPError):
        get(f"{served}/conda/{SNAP}/conda-forge/linux-64/absent-1.conda")
    with pytest.raises(urllib.error.HTTPError):
        get(f"{served}/manifests/secret.json")
    FakeS3Handler.deny.add("conda/conda-forge/linux-64/zlib-1.conda")
    with pytest.raises(urllib.error.HTTPError):
        get(f"{served}/conda/{SNAP}/conda-forge/linux-64/zlib-1.conda")
    requests = logged(tmp_path, 5)
    assert [(entry["kind"], entry["status"], entry["bytes"]) for entry in requests] == [
        ("pypi-index", 200, len(b"<html></html>")),
        ("conda-package", 200, 10),
        ("conda-package", 404, 0),
        ("unmapped", 404, 0),
        ("conda-package", 502, 0),
    ]
    assert requests[2]["path"] == f"/conda/{SNAP}/conda-forge/linux-64/absent-1.conda"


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


# ----- aggregate: one summary for the run instead of one per row ------------------------------------------------------

AGGREGATE = ROOT / "aggregate.py"
_AGGREGATE_SPEC = importlib.util.spec_from_file_location("escrow_aggregate", AGGREGATE)
assert _AGGREGATE_SPEC is not None and _AGGREGATE_SPEC.loader is not None
aggregate_module = importlib.util.module_from_spec(_AGGREGATE_SPEC)
_AGGREGATE_SPEC.loader.exec_module(aggregate_module)
OTHER = "b" * 64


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


def run_aggregate(tmp_path, records, *, snapshot=SNAP):
    directory = tmp_path / "records"
    directory.mkdir(exist_ok=True)
    for index, item in enumerate(records):
        (directory / f"package-escrow-report-{index}").mkdir()
        (directory / f"package-escrow-report-{index}" / "report.json").write_text(json.dumps(item))
    train = tmp_path / "release-train.json"
    train.write_text(
        json.dumps(
            {
                "package_escrow": {"snapshot": snapshot},
                "release_units": [{"packages": ["librmm", "rmm"]}, {"packages": ["libraft"]}, {"packages": []}],
            }
        )
    )
    summary = tmp_path / "summary.md"
    summary.write_text("")
    result = subprocess.run(
        [sys.executable, str(AGGREGATE), "--records", str(directory), "--train", str(train), "--summary", str(summary)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result, summary.read_text()


def pypi_refusal(name):
    return ("pypi-index", f"/pypi/{SNAP}/simple/{name}/")


def test_the_run_gets_one_table_and_the_train_own_refusals_are_not_warnings(tmp_path):
    records = [
        record("rmm--conda-cpp-build", "conda", conda=40),
        record("rmm--conda-cpp-build", "conda", conda=41, arch="arm64"),
        record("rmm--wheel-build", "wheel", pypi=6, refused=[pypi_refusal("librmm-cu12"), pypi_refusal("pip")]),
        record("raft--wheel-build", "wheel", pypi=9, refused=[pypi_refusal("libraft-cu13"), pypi_refusal("rmm-cu13")]),
    ]

    result, summary = run_aggregate(tmp_path, records)

    assert result.returncode == 0, result.stderr
    assert f"### Package escrow snapshot `{SNAP}`" in summary
    assert "| conda | 2 | 81 | 0 | 0 |" in summary
    assert "| wheel | 2 | 0 | 15 | 0 |" in summary
    assert "librmm-cu12" in summary and "built by this train" in summary
    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning")]
    assert warnings == ["::warning title=Package escrow refused 1 packages::pip (1 rows); see the run summary"]


def test_conda_rows_that_took_nothing_from_the_escrow_are_one_warning(tmp_path):
    records = [record(f"job{index}--conda-cpp-build", "conda", conda=0) for index in range(3)]
    records.append(record("ok--conda-python-build", "conda", conda=12))

    result, summary = run_aggregate(tmp_path, records)

    assert result.returncode == 0, result.stderr
    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning")]
    assert warnings == [
        "::warning title=Package escrow served no conda package::3 of 4 conda rows took no conda package "
        "from the escrow; see the run summary"
    ]
    assert "| conda | 4 | 12 | 0 | 3 |" in summary


def test_bucket_errors_are_one_warning(tmp_path):
    result, _ = run_aggregate(
        tmp_path, [record("a", "conda", conda=1, errors=2), record("b", "conda", conda=1, errors=1)]
    )
    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning")]
    assert warnings == [
        "::warning title=Package escrow could not read the bucket 3 times::in 2 rows; see the proxy logs"
    ]


def test_a_rerun_row_counts_once_with_its_latest_attempt(tmp_path):
    records = [
        record("a--conda-cpp-build", "conda", conda=0, attempt=1),
        record("a--conda-cpp-build", "conda", conda=5, attempt=2),
    ]

    result, summary = run_aggregate(tmp_path, records)

    assert result.returncode == 0, result.stderr
    assert "| conda | 1 | 5 | 0 | 0 |" in summary
    assert "::warning" not in result.stdout


def test_two_rows_of_one_attempt_that_report_the_same_row_fail_the_aggregate(tmp_path):
    records = [record("build", "", conda=3, cuda="", arch=""), record("build", "", conda=9, cuda="", arch="")]

    result, summary = run_aggregate(tmp_path, records)

    assert result.returncode != 0
    assert "2 records of attempt 1 report the same row" in result.stdout + result.stderr
    assert summary == "", "a summary that merged distinct rows would undercount them"


def test_a_record_downloaded_twice_counts_once(tmp_path):
    # A row's record can arrive both on its own and inside an attempt's merged artifact if a merge did not delete it.
    item = record("a--conda-cpp-build", "conda", conda=5)

    result, summary = run_aggregate(tmp_path, [item, dict(item)])

    assert result.returncode == 0, result.stderr
    assert "| conda | 1 | 5 | 0 | 0 |" in summary


def test_a_record_from_another_snapshot_fails_the_aggregate(tmp_path):
    result, summary = run_aggregate(
        tmp_path, [record("a", "conda", conda=1), record("b", "conda", conda=1, snapshot=OTHER)]
    )
    assert result.returncode != 0
    assert OTHER in result.stdout + result.stderr and summary == ""


def test_an_unreadable_record_fails_the_aggregate(tmp_path):
    result, summary = run_aggregate(tmp_path, [{"schema_version": 9}])
    assert result.returncode != 0 and summary == ""


def test_no_records_is_said_plainly_and_is_not_an_error(tmp_path):
    result, summary = run_aggregate(tmp_path, [])
    assert result.returncode == 0, result.stderr
    assert "No build row reported" in summary and "::warning" not in result.stdout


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
    assert inputs["job"]["required"] is True and inputs["family"]["required"] is True
    assert {name for name, spec in inputs.items() if not spec.get("required")} == {"cuda", "python", "arch", "image"}
    for name, variable in {
        "job": "RELEASE_CANDIDATE_JOB",
        "family": "RELEASE_CANDIDATE_ARTIFACT_FAMILY",
        "cuda": "RELEASE_CANDIDATE_MATRIX_CUDA_VERSION",
        "python": "RELEASE_CANDIDATE_MATRIX_PYTHON_VERSION",
        "arch": "RELEASE_CANDIDATE_MATRIX_ARCH",
        "image": "RELEASE_CANDIDATE_IMAGE_ROW",
    }.items():
        assert record["env"][variable] == f"${{{{ inputs.{name} }}}}"
    assert "GITHUB_STEP_SUMMARY" not in record["run"]
    assert upload["uses"] == "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
    assert upload["with"]["name"] == "${{ steps.record.outputs.artifact }}"
    assert upload["with"]["if-no-files-found"] == "error"


ROW_RECORDS = "package-escrow-report-*"
MERGED_RECORDS = "package-escrow-reports-*"


def test_summarize_action_downloads_every_row_record_and_aggregates_them():
    action = yaml.safe_load((ROOT / "summarize" / "action.yml").read_text())
    rows, merged, aggregate, _count, _merge = action["runs"]["steps"]
    for download in (rows, merged):
        assert download["uses"] == "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"
    assert rows["with"]["pattern"] == ROW_RECORDS
    # A re-run attempt also reads the records earlier attempts already merged.
    assert merged["with"]["pattern"] == MERGED_RECORDS
    assert rows["with"]["path"] == "${{ runner.temp }}/package-escrow-records/rows"
    assert merged["with"]["path"] == "${{ runner.temp }}/package-escrow-records/merged"
    assert '"${ACTION_PATH}/../aggregate.py"' in aggregate["run"]
    assert '--records "${RUNNER_TEMP}/package-escrow-records"' in aggregate["run"]
    assert '--summary "${GITHUB_STEP_SUMMARY}"' in aggregate["run"]


def test_summarize_action_merges_the_row_records_into_one_artifact_per_attempt():
    # Release run 50582001203 listed 146 package-escrow-report-* artifacts, one per build row, burying the rest.
    action = yaml.safe_load((ROOT / "summarize" / "action.yml").read_text())
    _rows, _merged, aggregate, count, merge = action["runs"]["steps"]
    assert merge["uses"] == "actions/upload-artifact/merge@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
    settings = merge["with"]
    assert settings["name"] == "package-escrow-reports-${{ github.run_attempt }}"
    assert settings["pattern"] == ROW_RECORDS
    assert settings["delete-merged"] is True
    assert settings["separate-directories"] is True
    assert settings["retention-days"] == 14
    # The merge runs even when the summary fails, but only when this attempt's rows left records: merging none fails.
    assert merge["if"] == "${{ always() && steps.count.outputs.records != '0' }}"
    assert count["id"] == "count" and "package-escrow-records/rows" in count["run"]
    # The two artifact names never match each other's pattern, so a merged artifact is never merged again.

    assert not fnmatch.fnmatchcase("package-escrow-reports-2", ROW_RECORDS)
    assert not fnmatch.fnmatchcase("package-escrow-report-2-0f1e", MERGED_RECORDS)
    assert action["runs"]["steps"].index(aggregate) < action["runs"]["steps"].index(merge)


def test_a_rerun_reads_an_earlier_attempts_merged_records_with_its_own(tmp_path):
    directory = tmp_path / "records"
    earlier = directory / "merged/package-escrow-reports-1"
    for index, item in enumerate(
        [record("a--conda-cpp-build", "conda", conda=0, attempt=1), record("b--conda-cpp-build", "conda", conda=3)]
    ):
        (earlier / f"package-escrow-report-1-{index}").mkdir(parents=True)
        (earlier / f"package-escrow-report-1-{index}" / "report.json").write_text(json.dumps(item))
    (directory / "rows/package-escrow-report-2-0").mkdir(parents=True)
    (directory / "rows/package-escrow-report-2-0/report.json").write_text(
        json.dumps(record("a--conda-cpp-build", "conda", conda=5, attempt=2))
    )

    rows = aggregate_module.latest(aggregate_module.read_records(directory))

    assert sorted((row["row"]["job"], row["attempt"], row["served"]["conda_packages"]) for row in rows) == [
        ("a--conda-cpp-build", 2, 5),
        ("b--conda-cpp-build", 1, 3),
    ]


def test_installer_probes_for_files_the_escrow_does_not_index_are_not_refusals(tmp_path):
    # rattler asks for notices, compressed and sharded repodata before it falls back to repodata.json; the escrow
    # indexes only repodata.json, so these 404s happen in every conda row.
    probes = [
        ("unmapped", f"/conda/{SNAP}/conda-forge/notices.json"),
        ("unmapped", f"/conda/{SNAP}/conda-forge/linux-64/repodata.json.zst"),
        ("unmapped", f"/conda/{SNAP}/conda-forge/linux-64/repodata.json.bz2"),
        ("unmapped", f"/conda/{SNAP}/conda-forge/noarch/repodata_shards.msgpack.zst"),
        ("unmapped", f"/conda/{SNAP}/conda-forge/linux-64/run_exports.json"),
        ("unmapped", f"/conda/{SNAP}/conda-forge/linux-64/run_exports.json.zst"),
    ]

    result, summary = run_aggregate(tmp_path, [record("a--conda-cpp-build", "conda", conda=5, refused=probes)])

    assert result.returncode == 0, result.stderr
    assert "::warning" not in result.stdout
    assert "notices.json" not in summary


def test_an_unmapped_package_path_is_still_a_refusal(tmp_path):
    # The proxy once refused every name starting with "_" (such as _openmp_mutex) as an unmapped path.
    refused = [("unmapped", f"/conda/{SNAP}/conda-forge/linux-64/_openmp_mutex-4.5-20_gnu.conda")]

    result, _ = run_aggregate(tmp_path, [record("a--conda-cpp-build", "conda", conda=5, refused=refused)])

    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning")]
    assert warnings == [
        "::warning title=Package escrow refused 1 packages::_openmp_mutex (1 rows); see the run summary"
    ]
