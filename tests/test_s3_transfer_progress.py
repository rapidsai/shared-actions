# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Release-candidate S3 transfers log one line per file, never the AWS CLI's running progress.

Without --no-progress the CLI rewrites a "Completed N MiB/N GiB ... with N file(s) remaining" line every few
megabytes, and Actions keeps each rewrite: 19,778 of the 20,891 log lines of 26.12 release run 46461538619's
cugraph-gnn python-build job (job 142050048756) came from dependency setup's downloads.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
RELEASE_ACTIONS = sorted(
    path
    for directory in ROOT.iterdir()
    if directory.is_dir() and (directory.name.startswith("release-candidate") or directory.name == "release-catalog")
    for path in directory.rglob("*.sh")
)
TRANSFER = re.compile(r"\baws\s+s3\s+(cp|sync|mv)\b")


def transfers(script):
    """Each `aws s3 cp|sync|mv` command in the script, with its backslash continuations joined."""
    logical = re.sub(r"\\\n\s*", " ", script.read_text())
    return [line for line in logical.splitlines() if TRANSFER.search(line) and not line.lstrip().startswith("#")]


def test_release_actions_have_s3_transfers_to_check():
    # Guards against the glob silently matching nothing. Dependency setup's three package downloads moved to
    # download_upstream.py, whose own test checks its command.
    assert sum(len(transfers(script)) for script in RELEASE_ACTIONS) >= 15


@pytest.mark.parametrize("script", RELEASE_ACTIONS, ids=lambda path: str(path.relative_to(ROOT)))
def test_every_release_s3_transfer_turns_off_progress(script):
    missing = [line.strip() for line in transfers(script) if "--no-progress" not in line]
    assert missing == []


def test_the_check_reads_a_command_split_across_lines(tmp_path):
    script = tmp_path / "copy.sh"
    script.write_text('aws s3 cp \\\n  "s3://bucket/key" \\\n  dest --no-progress\naws s3 cp a b\n# aws s3 cp c d\n')
    assert [("--no-progress" in line) for line in transfers(script)] == [True, False]
