# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

import re
import subprocess
from pathlib import Path

import pytest

_ACTION = Path(__file__).parents[1] / "release-candidate-dependencies"
_INDEXER = _ACTION / "index-conda-channel.sh"
_DOWNLOADER = _ACTION / "download-from-candidate.sh"

_RECORDING_CONDA = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"${CALL_LOG}"
"""
_RECORDING_PYTHON = """#!/usr/bin/env bash
if [[ "$1" == -c ]]; then
  exit 0
fi
printf '%s\\n' "$*" >>"${CALL_LOG}"
"""


def _index(tmp_path: Path, tool: str, script: str) -> list[str]:
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    fake = bin_directory / tool
    fake.write_text(script)
    fake.chmod(0o755)
    calls = tmp_path / "calls"
    subprocess.run(  # noqa: S603 - fixed script path with a test-controlled PATH
        ["/bin/bash", str(_INDEXER), "/candidate/channel"],
        env={"PATH": f"{bin_directory}:/usr/bin:/bin", "CALL_LOG": str(calls)},
        check=True,
        capture_output=True,
        text=True,
    )
    return calls.read_text().splitlines()


@pytest.mark.parametrize(
    ("tool", "script", "expected"),
    [
        ("conda", _RECORDING_CONDA, "index --threads 1 /candidate/channel"),
        ("python3", _RECORDING_PYTHON, "-m conda_index --threads 1 /candidate/channel"),
    ],
    ids=["conda", "conda-index-module"],
)
def test_candidate_channel_is_indexed_by_one_worker(tmp_path, tool, script, expected):
    # Every cugraph cpp row of release run 46293193320 failed with "sqlite3.OperationalError: database is locked":
    # conda-index starts one process per CPU, and they contend for one SQLite cache with a 5-second lock timeout.
    calls = _index(tmp_path, tool, script)
    if calls != [expected]:
        pytest.fail(f"candidate channel indexer ran {calls}, expected [{expected!r}]")


def test_same_run_downloader_indexes_with_one_worker():
    # The downloader is copied into a standalone wrapper, so it cannot call index-conda-channel.sh.
    calls = re.findall(r"^\s*conda index\b.*$", _DOWNLOADER.read_text(), flags=re.MULTILINE)

    if calls != ['  conda index --threads 1 "${destination}" >&2']:
        pytest.fail(f"same-run downloader indexes with {calls}")
