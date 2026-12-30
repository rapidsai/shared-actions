# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

import subprocess
from pathlib import Path

import pytest

_ACTION = Path(__file__).parents[1] / "release-candidate-dependencies"
_INDEXER = _ACTION / "index-conda-channel.sh"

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
    subprocess.run(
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
