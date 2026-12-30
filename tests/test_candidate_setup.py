# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

_SETUP = Path(__file__).parents[1] / "release-candidate-dependencies" / "setup.sh"


def _run_container_setup_without_a_channel(tmp_path, dependencies, prepare_conda_channel="false", extra_env=None):
    import os

    train = {
        "release_units": [
            {"id": "container:ci-images", "artifact_family": "container", "dependencies": dependencies},
            {"id": "conda:unrelated", "artifact_family": "conda", "dependencies": []},
            {"id": "conda:transitive", "artifact_family": "conda", "dependencies": ["conda:unrelated"]},
            {"id": "source:ci-images", "artifact_family": "source", "dependencies": []},
        ]
    }
    train_without_digest = json.dumps(train, sort_keys=True, separators=(",", ":"))
    train_sha256 = hashlib.sha256(train_without_digest.encode()).hexdigest()
    train["train_sha256"] = train_sha256
    train_path = tmp_path / "release-train.json"
    train_path.write_text(json.dumps(train), encoding="utf-8")

    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    aws = stub_bin / "aws"
    aws.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'if [[ "$1" != "s3" || "$2" != "cp" || "$3" != "--no-progress" || "$4" != *"/release-train.json" ]]; then\n'
        '  echo "unexpected aws request" >&2\n'
        "  exit 91\n"
        "fi\n"
        'cp "${CANDIDATE_TEST_TRAIN}" "$5"\n',
        encoding="utf-8",
    )
    aws.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "CANDIDATE_TEST_TRAIN": str(train_path),
        "GITHUB_ENV": str(tmp_path / "github-env"),
        "GITHUB_PATH": str(tmp_path / "github-path"),
        "RUNNER_TEMP": str(tmp_path / "runner-temp"),
        "GITHUB_REPOSITORY": "rapidsai/ci-imgs",
        "GITHUB_SHA": "f" * 40,
        "RELEASE_CANDIDATE_BUCKET": "candidate-test",
        "RELEASE_CANDIDATE_TRAIN_PREFIX": "train-state",
        "RELEASE_CANDIDATE_TRAIN_SHA256": train_sha256,
        "RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL": prepare_conda_channel,
        "RELEASE_CANDIDATE_ARTIFACT_FAMILY": "container",
        "RELEASE_CANDIDATE_UNIT_ID": "container:ci-images",
        "RELEASE_CANDIDATE_ARCH": "amd64",
        "RELEASE_CANDIDATE_CUDA_VERSION": "12.2",
        **(extra_env or {}),
    }
    return subprocess.run(
        ["/bin/bash", str(_SETUP)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


def test_container_without_conda_dependencies_may_skip_private_channel(tmp_path):
    result = _run_container_setup_without_a_channel(tmp_path, [])

    assert result.returncode != 0
    assert "private Conda channel" not in result.stderr
    assert "release train must lock rapids-cmake" in result.stderr


def test_container_with_conda_dependency_cannot_skip_private_channel(tmp_path):
    result = _run_container_setup_without_a_channel(tmp_path, ["conda:unrelated"])

    assert result.returncode != 0
    assert "train declares a Conda dependency but prepare-conda-channel is false" in result.stderr
    assert "release train must lock rapids-cmake" not in result.stderr


def test_container_transitive_conda_dependency_cannot_skip_private_channel(tmp_path):
    result = _run_container_setup_without_a_channel(tmp_path, ["conda:transitive"])

    assert result.returncode != 0
    assert "train declares a Conda dependency but prepare-conda-channel is false" in result.stderr


def test_container_unknown_dependency_cannot_be_treated_as_empty(tmp_path):
    result = _run_container_setup_without_a_channel(tmp_path, ["conda:missing"])

    assert result.returncode != 0
    assert "unable to verify candidate dependencies from the release train" in result.stderr
    assert "release train must lock rapids-cmake" not in result.stderr


def test_container_with_conda_dependency_keeps_private_channel_mode(tmp_path):
    result = _run_container_setup_without_a_channel(tmp_path, ["conda:unrelated"], prepare_conda_channel="true")

    assert result.returncode != 0
    assert "private Conda channel" not in result.stderr
    assert "train declares a Conda dependency but prepare-conda-channel is false" not in result.stderr
    assert "release train must lock rapids-cmake" in result.stderr


def test_maven_dependency_resolution_does_not_require_a_python_matrix():
    action = (Path(__file__).parents[1] / "release-candidate-dependencies" / "action.yml").read_text()

    python_input = action.split("  python-version:", maxsplit=1)[1].split("\nruns:", maxsplit=1)[0]
    if "required: false" not in python_input:
        pytest.fail("Maven candidate dependency action unexpectedly requires a Python matrix")


@pytest.mark.parametrize(
    ("producer", "message"),
    [
        ({"RELEASE_CANDIDATE_PRODUCER_REPOSITORY": "rapidsai/ci-imgs"}, "producer SHA is required"),
        ({"RELEASE_CANDIDATE_PRODUCER_SHA": "d" * 40}, "producer SHA requires a producer repository"),
        (
            {"RELEASE_CANDIDATE_PRODUCER_REPOSITORY": "rapidsai/ci-imgs", "RELEASE_CANDIDATE_PRODUCER_SHA": "main"},
            "producer SHA must be a full 40-character commit",
        ),
    ],
)
def test_candidate_setup_rejects_incomplete_producer_identity(tmp_path, producer, message):
    result = _run_container_setup_without_a_channel(tmp_path, [], extra_env=producer)

    assert result.returncode != 0
    assert message in result.stderr
    # Validation precedes the train download, so the workspace never receives a train.
    assert not (tmp_path / "runner-temp" / "release-candidate-dependencies" / "release-train.json").exists()


def test_candidate_setup_accepts_a_complete_producer_identity(tmp_path):
    result = _run_container_setup_without_a_channel(
        tmp_path,
        [],
        extra_env={
            "RELEASE_CANDIDATE_PRODUCER_REPOSITORY": "rapidsai/ci-imgs",
            "RELEASE_CANDIDATE_PRODUCER_SHA": "d" * 40,
        },
    )

    # The stub train lacks rapids-cmake, so setup stops there: past producer validation.
    assert "producer SHA" not in result.stderr
    assert "release train must lock rapids-cmake" in result.stderr


def test_candidate_dependency_action_forwards_the_producer_sha():
    action = (Path(__file__).parents[1] / "release-candidate-dependencies" / "action.yml").read_text()
    if "  producer-sha:" not in action or "RELEASE_CANDIDATE_PRODUCER_SHA: ${{ inputs.producer-sha }}" not in action:
        pytest.fail("candidate dependency action does not forward producer-sha to setup")


def test_candidate_setup_fails_closed_when_shared_implementation_revisions_drift():
    setup = _SETUP.read_text()

    expected_contracts = (
        '"gha-tools", "shared-actions", "shared-workflows"',
        'test("^[0-9a-f]{40}$")',
        '"${actual_repository}" != "${expected_repository}" || "${actual_revision}" != "${expected_revision}"',
        "RELEASE_CANDIDATE_SHARED_ACTIONS_REVISION",
        "RELEASE_CANDIDATE_SHARED_WORKFLOWS_REVISION",
    )
    missing = [contract for contract in expected_contracts if contract not in setup]
    if missing:
        pytest.fail(f"candidate implementation revision contract is incomplete: {missing}")


def test_direct_candidate_setup_skips_only_reusable_workflow_revision_check():
    setup = _SETUP.read_text()
    action = (Path(__file__).parents[1] / "release-candidate-dependencies" / "action.yml").read_text()

    if "implementation-mode:" not in action or "default: reusable" not in action:
        pytest.fail("candidate dependency action must default to reusable-workflow verification")
    if "RELEASE_CANDIDATE_IMPLEMENTATION_MODE: ${{ inputs.implementation-mode }}" not in action:
        pytest.fail("candidate dependency action does not pass its implementation mode")
    if 'implementation_mode="${RELEASE_CANDIDATE_IMPLEMENTATION_MODE:-reusable}"' not in setup:
        pytest.fail("candidate setup does not default to the reusable implementation mode")
    if '[[ "${implementation_mode}" != "reusable" && "${implementation_mode}" != "direct" ]]' not in setup:
        pytest.fail("candidate setup does not reject unsupported implementation modes")
    direct_mode = setup.split('if [[ "${implementation_mode}" == "reusable" ]]; then', maxsplit=1)
    if len(direct_mode) != 2 or '"shared-workflows"' not in direct_mode[1]:
        pytest.fail("the reusable-workflow source assertion is not guarded by implementation mode")
    if setup.index('"shared-actions"') > setup.index('if [[ "${implementation_mode}" == "reusable" ]]; then'):
        pytest.fail("direct mode must retain exact shared-actions source verification")
