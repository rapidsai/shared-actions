# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""Upstream candidate packages download several at a time and are each verified before setup trusts them."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tarfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "release-candidate-dependencies"))

import download_upstream
from download_upstream import DownloadError, download_all, plan

_SETUP = Path(__file__).parents[1] / "release-candidate-dependencies" / "setup.sh"
_KEY = "artifacts/cudf/" + "1" * 64


def _selection(path: str, content: bytes = b"bytes", **package) -> dict:
    return {
        "artifact_key": _KEY,
        "path": path,
        "release_catalog_key": "conda:cudf",
        "package": {"name": Path(path).name.split("-")[0], "platform": path.split("/")[0], **package},
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def _plan(tmp_path: Path, selected: list[dict], *, family: str = "conda", prepare: str = "true"):
    return plan(
        selected,
        bucket="candidates",
        channel=tmp_path / "channel",
        wheelhouse=tmp_path / "wheelhouse",
        workspace=tmp_path,
        family=family,
        prepare_conda_channel=prepare,
    )


def _store(objects: dict[str, bytes]):
    def fetch(source: str, target: Path) -> None:
        key = source.removeprefix("s3://candidates/")
        if key not in objects:
            raise DownloadError(f"unable to download {source}: not found")
        target.write_bytes(objects[key])

    return fetch


def test_packages_download_concurrently(tmp_path):
    # Verify of release run 46544503981's rows spent 69 s on 55 packages fetched one at a time, most of it starting a
    # new AWS CLI per package. Four fetches that each wait for all four to start only finish if they overlap.
    selected = [_selection(f"linux-64/pkg{index}-1.0-h0.conda", f"bytes {index}".encode()) for index in range(4)]
    started = threading.Barrier(4, timeout=10)
    objects = {f"{_KEY}/{item['path']}": f"bytes {index}".encode() for index, item in enumerate(selected)}
    fetch = _store(objects)

    def overlapping(source: str, target: Path) -> None:
        started.wait()
        fetch(source, target)

    download_all(_plan(tmp_path, selected), fetch=overlapping, workers=4)

    assert sorted(path.name for path in (tmp_path / "channel" / "linux-64").iterdir()) == [
        f"pkg{index}-1.0-h0.conda" for index in range(4)
    ]


def test_destinations_follow_package_type(tmp_path):
    selected = [
        _selection("linux-64/libcudf-1.0-h0.conda"),
        _selection("noarch/cudf-polars-1.0-py_0.conda"),
        _selection("cudf_cu13-1.0-cp312-abi3-manylinux_2_28_x86_64.whl"),
    ]

    downloads = _plan(tmp_path, selected)

    assert [download.destination for download in downloads] == [
        tmp_path / "channel" / "linux-64" / "libcudf-1.0-h0.conda",
        tmp_path / "channel" / "noarch" / "cudf-polars-1.0-py_0.conda",
        tmp_path / "wheelhouse" / "cudf_cu13-1.0-cp312-abi3-manylinux_2_28_x86_64.whl",
    ]
    assert all(download.source.startswith(f"s3://candidates/{_KEY}/") for download in downloads)


def test_every_failure_is_reported_and_no_unverified_file_is_left(tmp_path):
    good = _selection("linux-64/good-1.0-h0.conda", b"good")
    tampered = _selection("linux-64/tampered-1.0-h0.conda", b"catalog bytes")
    missing = _selection("linux-64/missing-1.0-h0.conda", b"missing")
    objects = {f"{_KEY}/{good['path']}": b"good", f"{_KEY}/{tampered['path']}": b"other bytes"}

    with pytest.raises(DownloadError) as raised:
        download_all(_plan(tmp_path, [good, tampered, missing]), fetch=_store(objects), workers=3)

    message = str(raised.value)
    assert "tampered-1.0-h0.conda does not match its catalog sha256" in message
    assert "missing-1.0-h0.conda" in message
    assert "not found" in message
    platform = tmp_path / "channel" / "linux-64"
    assert sorted(path.name for path in platform.iterdir()) == ["good-1.0-h0.conda"]


@pytest.mark.parametrize(
    ("selection", "family", "prepare", "message"),
    [
        ({**_selection("linux-64/a-1.0-h0.conda"), "artifact_key": "artifacts/cudf/short"}, "conda", "true", "unsafe"),
        ({**_selection("linux-64/a-1.0-h0.conda"), "artifact_key": None}, "conda", "true", "unsafe"),
        (_selection("/linux-64/a-1.0-h0.conda"), "conda", "true", "unsafe"),
        (_selection("linux-64/../a-1.0-h0.conda"), "conda", "true", "unsafe"),
        (_selection("linux-64/a-1.0-h0.conda"), "conda", "false", "prepare-conda-channel is false"),
        (_selection("win-64/a-1.0-h0.conda"), "conda", "true", "unsupported platform: win-64"),
        (_selection("cudf-1.0.tar.gz"), "conda", "true", "archive dependency is unsupported for conda"),
        (_selection("cudf-1.0.zip"), "conda", "true", "unsupported package type"),
        ({**_selection("linux-64/a-1.0-h0.conda"), "sha256": "0" * 63}, "conda", "true", "no valid sha256"),
    ],
)
def test_unsafe_or_unsupported_selections_stop_before_any_download(tmp_path, selection, family, prepare, message):
    with pytest.raises(DownloadError, match=message):
        _plan(tmp_path, [_selection("linux-64/ok-1.0-h0.conda"), selection], family=family, prepare=prepare)

    assert not (tmp_path / "channel").exists()


def test_one_destination_is_downloaded_once_and_conflicting_bytes_are_refused(tmp_path):
    first = _selection("linux-64/a-1.0-h0.conda", b"same")
    again = {**first, "artifact_key": "artifacts/cudf/" + "2" * 64}

    assert len(_plan(tmp_path, [first, again])) == 1
    with pytest.raises(DownloadError, match="two different packages would be written to"):
        _plan(tmp_path, [first, _selection("linux-64/a-1.0-h0.conda", b"different")])


def _maven_archive() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        data = b"<project/>"
        member = tarfile.TarInfo("ai/rapids/cuvs/1.0/cuvs-1.0.pom")
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))
    return buffer.getvalue()


def test_maven_archives_are_verified_then_extracted(tmp_path):
    content = _maven_archive()
    selection = _selection("cuvs-java-1.0.tar.gz", content, ecosystem="maven")
    downloads = _plan(tmp_path, [selection], family="maven")

    download_all(downloads, fetch=_store({f"{_KEY}/{selection['path']}": content}), workers=1)
    download_upstream.extract_maven(downloads, tmp_path / "maven-repository")

    assert (tmp_path / "maven-repository" / "ai/rapids/cuvs/1.0/cuvs-1.0.pom").read_bytes() == b"<project/>"


def test_cli_reports_failures_and_exits_1(tmp_path, monkeypatch, capsys):
    selected = tmp_path / "selected.json"
    selected.write_text(json.dumps([_selection("linux-64/a-1.0-h0.conda")]))
    monkeypatch.setattr(download_upstream, "_aws_fetch", _store({}))

    status = download_upstream.main(
        [
            "--selected",
            str(selected),
            "--bucket",
            "candidates",
            "--channel",
            str(tmp_path / "channel"),
            "--wheelhouse",
            str(tmp_path / "wheelhouse"),
            "--workspace",
            str(tmp_path),
            "--family",
            "conda",
            "--prepare-conda-channel",
            "true",
        ]
    )

    assert status == 1
    assert "not found" in capsys.readouterr().err


def test_the_cli_download_logs_one_line_per_file(tmp_path, monkeypatch):
    # The AWS CLI's running progress filled 19,778 log lines of one row (tests/test_s3_transfer_progress.py).
    calls = []
    monkeypatch.setattr(
        download_upstream.subprocess,
        "run",
        lambda arguments, **_options: calls.append(arguments) or SimpleNamespace(returncode=0, stderr=""),
    )

    download_upstream._aws_fetch("s3://candidates/key", tmp_path / "target")

    assert calls[0][1:4] == ["s3", "cp", "--no-progress"]


def test_setup_downloads_through_the_concurrent_helper():
    setup = _SETUP.read_text()
    upstream = setup.split('python3 "${script_directory}/download_upstream.py"', maxsplit=1)
    assert len(upstream) == 2, "setup must download upstream packages with download_upstream.py"
    arguments = upstream[1].split("\n\n", maxsplit=1)[0]
    for argument in ('--selected "${selected}"', '--channel "${channel}"', '--wheelhouse "${wheelhouse}"'):
        assert argument in arguments
    assert "verify_download" not in setup
    assert "while IFS= read -r selection; do" not in setup
