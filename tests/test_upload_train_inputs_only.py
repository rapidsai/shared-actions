# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""The catalog upload's package escrow check for a job that set up the train's inputs alone.

A row may upload only if it read exactly the escrow snapshot its train names. docker's multiarch manifest job installs
nothing, so it reads no snapshot, and release run 50162321537 refused its upload ("this row read package escrow
snapshot 'none'"). Train-inputs-only setup says so to the upload, which then requires that no snapshot was read.
"""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[1]
_UPLOAD = _ROOT / "release-catalog" / "upload-candidate-s3.sh"
_SETUP = _ROOT / "release-candidate-dependencies" / "setup.sh"
# The upload uses mapfile, which macOS's /bin/bash 3.2 lacks; CI runs a current bash.
_BASH = shutil.which("bash") or "bash"
SNAPSHOT = "e" * 64
REVISIONS = {"gha-tools": "2" * 40, "shared-actions": "1" * 40, "shared-workflows": "3" * 40}
REPOSITORIES = {
    "gha-tools": "rapidsai/gha-tools",
    "shared-actions": "rapidsai/shared-actions",
    "shared-workflows": "rapidsai/shared-workflows",
}
ESCROW_REFUSAL = "read package escrow snapshot"
PAST_THE_CHECK = "unexpected aws request after the train"
NEXT_CHECK = "release train source revision mappings are missing"


def _run(tmp_path, **overrides):
    train = {
        "package_escrow": {"snapshot": SNAPSHOT},
        "release_units": [{"id": "container:rapids-docker", "artifact_family": "container", "dependencies": []}],
    }
    digest = hashlib.sha256(json.dumps(train, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    train_path = tmp_path / "release-train.json"
    train_path.write_text(json.dumps({**train, "train_sha256": digest}), encoding="utf-8")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "release-catalog-entries.docker-index-base-cuda13.json").write_text(
        json.dumps({"entries": [{"release_catalog_key": "container:rapids-docker"}]}), encoding="utf-8"
    )
    (tmp_path / "build-inputs.json").write_text("{}", encoding="utf-8")
    (tmp_path / "source-inputs.json").write_text("{}", encoding="utf-8")
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    aws = stub_bin / "aws"
    aws.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1 $2 $3" == "s3 cp --no-progress" && "$4" == *"/release-train.json" ]]; then\n'
        '  cp "${CANDIDATE_TEST_TRAIN}" "$5"; exit 0\n'
        "fi\n"
        f'echo "{PAST_THE_CHECK}" >&2\n'
        "exit 91\n",
        encoding="utf-8",
    )
    aws.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "CANDIDATE_TEST_TRAIN": str(train_path),
        "GITHUB_REPOSITORY": "rapidsai/release-tracking",
        "GITHUB_RUN_ID": "1",
        "GITHUB_RUN_ATTEMPT": "1",
        "RELEASE_ARTIFACT_DIRECTORY": str(bundle),
        "RELEASE_CANDIDATE_BUCKET": "candidate-test",
        "RELEASE_CANDIDATE_CONTENT_PREFIX": "artifacts",
        "RELEASE_CANDIDATE_TRAIN_PREFIX": "train-state",
        "RELEASE_CANDIDATE_TRAIN_SHA256": digest,
        "RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REVISIONS": json.dumps(REVISIONS),
        "RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REPOSITORIES": json.dumps(REPOSITORIES),
        "RELEASE_CANDIDATE_GHA_TOOLS_REVISION": REVISIONS["gha-tools"],
        "RELEASE_CANDIDATE_CATALOG_SHARED_ACTIONS_REPOSITORY": "rapidsai/shared-actions",
        "RELEASE_CANDIDATE_CATALOG_SHARED_ACTIONS_REVISION": REVISIONS["shared-actions"],
        "RELEASE_CANDIDATE_BUILD_INPUTS": str(tmp_path / "build-inputs.json"),
        "RELEASE_CANDIDATE_SOURCE_INPUTS": str(tmp_path / "source-inputs.json"),
        "RELEASE_SOURCE_ARTIFACT_NAME": "docker-index-base-cuda13",
        "RELEASE_CANDIDATE_PRODUCER_REPOSITORY": "rapidsai/docker",
        "RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY": "true",
    }
    for name in ("PACKAGE_ESCROW_SNAPSHOT", "RELEASE_CANDIDATE_ROW_REUSE_KEY", "RELEASE_CANDIDATE_UPSTREAM_INPUTS"):
        env.pop(name, None)
    for name, value in overrides.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return subprocess.run([_BASH, str(_UPLOAD)], env=env, check=False, capture_output=True, text=True)  # noqa: S603


def test_a_train_inputs_only_job_that_read_no_snapshot_passes_the_escrow_check(tmp_path):
    result = _run(tmp_path)

    assert ESCROW_REFUSAL not in result.stderr  # noqa: S101
    # This minimal train stops at the check after the escrow's, which proves the job got past it.
    assert NEXT_CHECK in result.stderr  # noqa: S101


@pytest.mark.parametrize("mode", [None, "false"])
def test_a_row_that_read_no_snapshot_is_still_refused(tmp_path, mode):
    result = _run(tmp_path, RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY=mode)

    assert result.returncode != 0  # noqa: S101
    assert f"this row read package escrow snapshot 'none', but its train names '{SNAPSHOT}'" in result.stderr  # noqa: S101
    assert PAST_THE_CHECK not in result.stderr  # noqa: S101
    assert NEXT_CHECK not in result.stderr  # noqa: S101


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"PACKAGE_ESCROW_SNAPSHOT": SNAPSHOT}, "a train-inputs-only job installs nothing, but it read package escrow"),
        ({"RELEASE_CANDIDATE_UPSTREAM_INPUTS": "upstream.json"}, "a train-inputs-only job has no upstream inputs"),
        ({"RELEASE_CANDIDATE_ROW_REUSE_KEY": "f" * 64}, "a train-inputs-only job has no row reuse key"),
        ({"RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY": "yes"}, "RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY must be true or false"),
    ],
)
def test_a_train_inputs_only_job_that_took_inputs_is_refused_before_any_request(tmp_path, overrides, message):
    result = _run(tmp_path, **overrides)

    assert result.returncode != 0  # noqa: S101
    assert message in result.stderr  # noqa: S101
    assert PAST_THE_CHECK not in result.stderr  # noqa: S101
    assert NEXT_CHECK not in result.stderr  # noqa: S101


def test_setup_tells_the_upload_which_mode_it_ran_in():
    setup = _SETUP.read_text(encoding="utf-8")
    # Both modes write it, so a full setup later in a job overrides an earlier train-inputs-only one.
    assert setup.count("printf 'RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY=true\\n'") == 1  # noqa: S101
    assert setup.count("printf 'RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY=false\\n'") == 1  # noqa: S101
