#!/usr/bin/env python3
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Serve one escrow snapshot to pixi, rattler-build and uv on 127.0.0.1, reading the escrow bucket with SigV4.

pixi and uv cannot sign S3 requests, so this read-through proxy does it with the job's AWS credentials
(AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN, as aws-actions/configure-aws-credentials exports them).
It uses only the standard library on purpose: it must start when conda.anaconda.org and PyPI are unreachable, so it
cannot depend on installing boto3 from PyPI.

Only four URL shapes are served, and every other path is a 404 that never reaches S3. ``map_path`` and the bucket layout
are the same as release-scripts' ``release_platform/escrow_index.py`` (its tests carry the same cases)::

    /conda/<snapshot>/<channel>/<subdir>/repodata.json   ->  index/<snapshot>/conda/<channel>/<subdir>/repodata.json
    /conda/<snapshot>/<channel>/<subdir>/<package>       ->  conda/<channel>/<subdir>/<package>
    /pypi/<snapshot>/simple/[<project>/]                 ->  index/<snapshot>/pypi/simple/[<project>/]index.html
    /pypi/<snapshot>/files/<aa>/<sha256>/<file>          ->  pypi/<aa>/<sha256>/<file>

Integrity is checked by the tools: repodata carries each package's sha256 and the PEP 503 links carry ``#sha256=``.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import hmac
import http.server
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

CHUNK = 1024 * 1024
EMPTY_PAYLOAD_SHA256 = hashlib.sha256(b"").hexdigest()

_SNAPSHOT = re.compile(r"[0-9a-f]{64}")
_SHA256 = _SNAPSHOT
_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+=-]*")
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-[0-9]")
_RANGE = re.compile(r"bytes=[0-9]+-[0-9]*")


@dataclass(frozen=True)
class Credentials:
    access_key: str
    secret_key: str
    token: str | None = None


def credentials_from_environment(environment: Mapping[str, str]) -> Credentials:
    """Read the job's AWS credentials; a missing key stops the proxy rather than sending unsigned requests."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        if not environment.get(name):
            raise SystemExit(f"escrow proxy: {name} is not set; configure AWS credentials before starting the proxy")
    return Credentials(
        environment["AWS_ACCESS_KEY_ID"],
        environment["AWS_SECRET_ACCESS_KEY"],
        environment.get("AWS_SESSION_TOKEN") or None,
    )


# ----- SigV4 for S3 ------------------------------------------------------------------------------------------------


def encode_key(key: str) -> str:
    """The canonical S3 object path: each byte but ``A-Za-z0-9-_.~`` and ``/`` percent-encoded, once."""
    return quote(key, safe="/")


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def sign_request(
    method: str,
    host: str,
    canonical_path: str,
    credentials: Credentials,
    region: str,
    amz_date: str,
    byte_range: str | None,
) -> dict[str, str]:
    """Headers (including Authorization) for a bodyless S3 GET or HEAD, signed with AWS Signature Version 4."""
    headers = {"host": host, "x-amz-content-sha256": EMPTY_PAYLOAD_SHA256, "x-amz-date": amz_date}
    if credentials.token:
        headers["x-amz-security-token"] = credentials.token
    if byte_range:
        headers["range"] = byte_range
    names = sorted(headers)
    canonical_headers = "".join(f"{name}:{headers[name].strip()}\n" for name in names)
    signed_headers = ";".join(names)
    canonical_request = "\n".join([method, canonical_path, "", canonical_headers, signed_headers, EMPTY_PAYLOAD_SHA256])
    day = amz_date[:8]
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + credentials.secret_key).encode(), day), region), "s3"), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    result = {name: value for name, value in headers.items() if name != "host"}
    if byte_range:
        result["Range"] = result.pop("range")
    result["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={credentials.access_key}/{scope}, SignedHeaders={signed_headers}, "
        f"Signature={signature}"
    )
    return result


# ----- request paths -----------------------------------------------------------------------------------------------


def _map_conda(snapshot: str, rest: list[str]) -> str | None:
    if len(rest) < 3 or not all(_COMPONENT.fullmatch(part) for part in rest):
        return None
    if rest[-1] == "repodata.json":
        return f"index/{snapshot}/conda/{'/'.join(rest)}"
    return f"conda/{'/'.join(rest)}" if rest[-1].endswith((".conda", ".tar.bz2")) else None


def _map_pypi(snapshot: str, rest: list[str]) -> str | None:
    if rest[0] == "simple":
        names = rest[1:]
        if names in ([], [""]):
            return f"index/{snapshot}/pypi/simple/index.html"
        if len(names) in {1, 2} and _COMPONENT.fullmatch(names[0]) and names[1:] in ([], [""]):
            return f"index/{snapshot}/pypi/simple/{names[0]}/index.html"
        return None
    if rest[0] == "files" and len(rest) == 4:
        _files, prefix, digest, filename = rest
        valid = _SHA256.fullmatch(digest) and prefix == digest[:2] and _COMPONENT.fullmatch(filename)
        if valid and filename.endswith((".whl", ".tar.gz", ".zip")):
            return f"pypi/{prefix}/{digest}/{filename}"
    return None


def map_path(path: str) -> str | None:
    """Map a request path to a bucket key, or None for anything the proxy does not serve."""
    parts = [unquote(part) for part in path.split("/")]
    if len(parts) < 4 or parts[0] != "" or not _SNAPSHOT.fullmatch(parts[2]):
        return None
    mapper = {"conda": _map_conda, "pypi": _map_pypi}.get(parts[1])
    return None if mapper is None else mapper(parts[2], parts[3:])


# ----- S3 ----------------------------------------------------------------------------------------------------------


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A wrong-region answer is a redirect; following it would resend credentials, so it is an error instead."""

    def redirect_request(self, *_args, **_kwargs):  # type: ignore[no-untyped-def]
        return None


_OPENER = urllib.request.build_opener(_NoRedirects)


class Bucket:
    def __init__(self, bucket: str, region: str, credentials: Credentials, endpoint_url: str | None) -> None:
        self.bucket, self.region, self.credentials = bucket, region, credentials
        if endpoint_url:  # path-style, for tests against a local fake
            parsed = urlparse(endpoint_url)
            self.base, self.host, self.prefix = endpoint_url.rstrip("/"), parsed.netloc, f"/{bucket}"
        else:
            self.host = f"{bucket}.s3.{region}.amazonaws.com"
            self.base, self.prefix = f"https://{self.host}", ""

    def request(self, method: str, key: str, byte_range: str | None = None):  # type: ignore[no-untyped-def]
        path = f"{self.prefix}/{encode_key(key)}"
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        headers = sign_request(method, self.host, path, self.credentials, self.region, stamp, byte_range)
        request = urllib.request.Request(self.base + path, headers=headers, method=method)  # noqa: S310
        # The URL is https://<bucket>.s3.<region>.amazonaws.com (validated arguments) or a test endpoint.
        return _OPENER.open(request, timeout=60)  # nosec B310


def _content_type(key: str) -> str:
    if key.endswith(".json"):
        return "application/json"
    return "text/html" if key.endswith(".html") else "application/octet-stream"


class Handler(http.server.BaseHTTPRequestHandler):
    bucket: Bucket

    def log_message(self, format: str, *args: object) -> None:
        return

    def _serve(self, method: str) -> None:
        key = map_path(urlparse(self.path).path)
        if key is None:
            self.send_error(404)
            return
        byte_range = self.headers.get("Range")
        if byte_range is not None and not _RANGE.fullmatch(byte_range):
            self.send_error(416)
            return
        try:
            response = self.bucket.request(method, key, byte_range)
        except urllib.error.HTTPError as error:
            self.send_error(404 if error.code == 404 else 502, f"escrow bucket answered {error.code}")
            return
        except (urllib.error.URLError, OSError) as error:
            self.send_error(502, f"escrow bucket unreachable: {error}")
            return
        with response:
            self.send_response(206 if response.status == 206 else 200)
            self.send_header("Content-Type", _content_type(key))
            self.send_header("Content-Length", response.headers["Content-Length"])
            self.send_header("Accept-Ranges", "bytes")
            if response.headers.get("Content-Range"):
                self.send_header("Content-Range", response.headers["Content-Range"])
            self.end_headers()
            if method == "GET":
                while chunk := response.read(CHUNK):
                    self.wfile.write(chunk)

    def do_GET(self) -> None:
        self._serve("GET")

    def do_HEAD(self) -> None:
        self._serve("HEAD")


def main(argv: list[str] | None = None, environment: Mapping[str, str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--endpoint-url", help="Path-style S3 endpoint, for tests only.")
    parser.add_argument("--port", type=int, default=0, help="0 picks a free port.")
    parser.add_argument("--port-file", required=True, type=Path, help="Written, atomically, once the proxy is serving.")
    arguments = parser.parse_args(argv)
    for name, pattern, value in (
        ("snapshot", _SNAPSHOT, arguments.snapshot),
        ("bucket", _BUCKET, arguments.bucket),
        ("region", _REGION, arguments.region),
    ):
        if not pattern.fullmatch(value):
            raise SystemExit(f"escrow proxy: {name} {value!r} is not valid")
    credentials = credentials_from_environment(os.environ if environment is None else environment)
    bucket = Bucket(arguments.bucket, arguments.region, credentials, arguments.endpoint_url)
    # Serve nothing unless the snapshot is readable: a wrong id, role or region fails here, not in a tool later.
    try:
        bucket.request("HEAD", f"index/{arguments.snapshot}/snapshot.json").close()
    except (urllib.error.URLError, OSError) as error:
        raise SystemExit(
            f"escrow proxy: snapshot {arguments.snapshot} is not readable in {arguments.bucket}: {error}"
        ) from error
    handler = type("EscrowProxyHandler", (Handler,), {"bucket": bucket})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", arguments.port), handler)
    temporary = arguments.port_file.with_name(arguments.port_file.name + ".tmp")
    temporary.write_text(f"{server.server_address[1]}\n")
    temporary.replace(arguments.port_file)
    server.serve_forever()


if __name__ == "__main__":
    main()
    sys.exit(0)
