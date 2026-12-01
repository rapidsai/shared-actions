# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""Download and verify the upstream candidate packages a row installs, several at a time.

setup.sh fetched upstream_selection.py's packages one at a time with a new AWS CLI process each. A row of release run
46544503981 spent 69 s on 55 packages, about 38 s of it starting the CLI. The row container has the AWS CLI but not
boto3, so this keeps the CLI and overlaps the calls.

Every location is checked before anything is fetched. Each package lands under a temporary name and is renamed into
place only once its bytes match the catalog sha256, so the channel and wheelhouse never hold an unverified file. All
downloads finish before any failure is reported, and the report names every failed package.

A failed fetch is retried (ATTEMPTS in all, with a short backoff): release run 46564508553's cuvs java-build row lost
one download with no error text and passed on rerun. Bytes that do not match the catalog are never retried, and a
fetch that fails every attempt still fails the row.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess  # nosec B404 - the AWS CLI with fixed arguments
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from extract_maven_repository import extract_repository

WORKERS = 8
ATTEMPTS = 3
BACKOFF_SECONDS = 5
_ARTIFACT_KEY = re.compile(r"artifacts/[^/]+/[0-9a-f]{64}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_CONDA_PLATFORMS = {"linux-64", "linux-aarch64", "noarch"}
_ARCHIVE_FAMILIES = {"maven", "docs", "container"}


class DownloadError(Exception):
    """A package that cannot be placed, fetched or proven."""


@dataclass(frozen=True)
class Download:
    source: str
    destination: Path
    sha256: str
    maven: bool


def plan(
    selected: list[dict[str, Any]],
    *,
    bucket: str,
    channel: Path,
    wheelhouse: Path,
    workspace: Path,
    family: str,
    prepare_conda_channel: str,
) -> list[Download]:
    """Check every selection and say where each goes, before anything is fetched."""
    downloads: dict[Path, Download] = {}
    for selection in selected:
        artifact_key = selection.get("artifact_key") or ""
        artifact_path = str(selection.get("path") or "")
        if (
            not isinstance(artifact_key, str)
            or _ARTIFACT_KEY.fullmatch(artifact_key) is None
            or not artifact_path
            or artifact_path.startswith("/")
            or ".." in artifact_path
        ):
            raise DownloadError("candidate catalog contains an unsafe dependency location")
        sha256 = selection.get("sha256")
        if not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None:
            raise DownloadError(f"candidate catalog entry has no valid sha256: {artifact_path}")
        package = selection.get("package") or {}
        name = Path(artifact_path).name
        maven = False
        if artifact_path.endswith((".conda", ".tar.bz2")):
            if prepare_conda_channel != "true":
                raise DownloadError("train declares a Conda dependency but prepare-conda-channel is false")
            platform = package.get("platform") or ""
            if platform not in _CONDA_PLATFORMS:
                raise DownloadError(f"candidate Conda package has unsupported platform: {platform}")
            destination = channel / platform / name
        elif artifact_path.endswith(".whl"):
            # upstream_selection.py already kept only wheels this row can install.
            destination = wheelhouse / name
        elif artifact_path.endswith(".tar.gz"):
            if family not in _ARCHIVE_FAMILIES:
                raise DownloadError(f"candidate archive dependency is unsupported for {family}: {artifact_path}")
            discriminator = hashlib.sha256(f"{artifact_key}/{artifact_path}".encode()).hexdigest()[:16]
            destination = workspace / f"{discriminator}-{name}"
            maven = package.get("ecosystem") == "maven"
        else:
            raise DownloadError(f"candidate catalog has unsupported package type: {artifact_path}")
        download = Download(f"s3://{bucket}/{artifact_key}/{artifact_path}", destination, sha256, maven)
        earlier = downloads.get(destination)
        if earlier is not None and earlier.sha256 != sha256:
            raise DownloadError(f"two different packages would be written to {destination}")
        # The same bytes from two producing jobs are one file in the channel.
        downloads.setdefault(destination, download)
    return list(downloads.values())


def download_all(
    downloads: list[Download],
    *,
    fetch: Callable[[str, Path], None],
    workers: int = WORKERS,
    attempts: int = ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Fetch and verify every download, ``workers`` at a time; raise naming each one that failed."""

    def try_fetch(download: Download, partial: Path) -> DownloadError | None:
        try:
            fetch(download.source, partial)
        except DownloadError as error:
            return error
        return None

    def fetch_with_retries(download: Download, partial: Path) -> None:
        for attempt in range(1, attempts + 1):
            error = try_fetch(download, partial)
            if error is None:
                return
            if attempt == attempts:
                raise DownloadError(f"{download.source} failed {attempts} attempts; last: {error}") from error
            print(f"retrying {download.source} after attempt {attempt} of {attempts}: {error}", flush=True)
            partial.unlink(missing_ok=True)
            sleep(BACKOFF_SECONDS * attempt)

    def one(download: Download) -> tuple[bool, str]:
        """(verified, log line or failure); a failure is returned so every download finishes before any is reported."""
        partial = download.destination.with_name(f".{download.destination.name}.partial")
        try:
            download.destination.parent.mkdir(parents=True, exist_ok=True)
            fetch_with_retries(download, partial)
            if _sha256(partial) != download.sha256:
                return False, f"downloaded {download.source} does not match its catalog sha256 {download.sha256}"
            os.replace(partial, download.destination)
            return True, f"verified {download.source} ({download.destination.stat().st_size} bytes)"
        except (DownloadError, OSError) as error:
            return False, str(error)
        finally:
            partial.unlink(missing_ok=True)

    failures = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for verified, message in pool.map(one, downloads):
            if verified:
                print(message, flush=True)
            else:
                failures.append(message)
    if failures:
        raise DownloadError("\n".join(failures))


def extract_maven(downloads: list[Download], repository: Path) -> bool:
    """Unpack each verified Maven archive into ``repository``; say whether there was one."""
    archives = [download.destination for download in downloads if download.maven]
    for archive in archives:
        extract_repository(archive, repository)
    return bool(archives)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _aws_fetch(source: str, target: Path) -> None:
    result = subprocess.run(  # noqa: S603 # nosec B603 - the AWS CLI with fixed arguments
        [shutil.which("aws") or "aws", "s3", "cp", "--no-progress", "--only-show-errors", source, str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise DownloadError(f"unable to download {source}: {_cli_failure(result)}")


def _cli_failure(result: Any) -> str:
    """The CLI's exit code (and the signal that killed it) with whatever it printed, so a failure says why."""
    code = f"exit code {result.returncode}"
    if result.returncode < 0:
        number = -result.returncode
        try:
            name = signal.Signals(number).name
        except ValueError:
            name = ""
        code += f" (killed by signal {number}{' ' + name if name else ''})"
    output = [f"{stream}: {text.strip()}" for stream, text in (("stdout", result.stdout), ("stderr", result.stderr))]
    return "; ".join([code, *(line for line in output if not line.endswith(": "))])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selected", required=True, type=Path, help="upstream_selection.py's output.")
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--channel", required=True, type=Path)
    parser.add_argument("--wheelhouse", required=True, type=Path)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--family", required=True)
    parser.add_argument("--prepare-conda-channel", required=True)
    parser.add_argument("--maven-repository", type=Path, help="Where to unpack Maven archives.")
    parser.add_argument("--workers", type=int, default=WORKERS)
    args = parser.parse_args(argv)
    if not args.bucket:
        parser.error("--bucket must not be empty")
    try:
        downloads = plan(
            json.loads(args.selected.read_text()),
            bucket=args.bucket,
            channel=args.channel,
            wheelhouse=args.wheelhouse,
            workspace=args.workspace,
            family=args.family,
            prepare_conda_channel=args.prepare_conda_channel,
        )
        download_all(downloads, fetch=_aws_fetch, workers=args.workers)
        if any(download.maven for download in downloads):
            if args.maven_repository is None:
                raise DownloadError("a Maven archive dependency needs --maven-repository")
            extract_maven(downloads, args.maven_repository)
    except (DownloadError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print(f"verified {len(downloads)} upstream candidate package(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
