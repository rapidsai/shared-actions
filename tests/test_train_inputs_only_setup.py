# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""Dependency setup in train-inputs-only mode, for a job that publishes from the train but installs nothing.

docker's multiarch manifest job publishes an OCI index built from its two arch images. Its S3 upload needs the
train's implementation revisions and the source and build input records, which only dependency setup wrote; the job
ran without it and failed (release run 50096370162, job 154593964435). Full setup would stage the whole conda
closure of one architecture for a job that installs none of it, so this mode stops once the train is verified.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

_ACTION_DIRECTORY = Path(__file__).parents[1] / "release-candidate-dependencies"
_SETUP = _ACTION_DIRECTORY / "setup.sh"
_SOURCE_INPUTS = _ACTION_DIRECTORY / "write-source-inputs.sh"
_ROW_KEY_INPUTS = _ACTION_DIRECTORY / "row_key_inputs.py"
_ACTION = _ACTION_DIRECTORY / "action.yml"

SHARED_ACTIONS = "1" * 40
REVISIONS = {"gha-tools": "2" * 40, "shared-actions": SHARED_ACTIONS, "shared-workflows": "3" * 40}
DOCKER_SHA = "4" * 40


def _train():
    train = {
        "release_version": "26.12",
        "release_units": [
            {
                "id": "container:rapids-docker",
                "artifact_family": "container",
                "dependencies": ["conda:rmm", "source:docker"],
            },
            {"id": "conda:rmm", "artifact_family": "conda", "dependencies": []},
            {
                "id": "source:docker",
                "artifact_family": "source",
                "repository": "docker",
                "source_revision": DOCKER_SHA,
                "dependencies": [],
            },
        ],
        "source_revisions": {"docker": DOCKER_SHA},
        "github_repositories": {"docker": "rapidsai/docker"},
        "build_tool_revisions": {
            "dependency-file-generator": "5" * 40,
            "rapids-build-backend": "6" * 40,
            "rapids-cmake": "7" * 40,
        },
        "build_implementation_revisions": REVISIONS,
        "candidate_build_policy": {"sccache": False},
        "input_receipts": {
            "locks": {"path": "receipts/locks.json", "sha256": "8" * 64},
            "variants": {"path": "receipts/variants.json", "sha256": "9" * 64},
        },
    }
    digest = hashlib.sha256(json.dumps(train, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {**train, "train_sha256": digest}


def _run(tmp_path, **overrides):
    """Run setup with an aws that serves only the train and a git that must not run; returns (process, aws log)."""
    train = _train()
    train_path = tmp_path / "release-train.json"
    train_path.write_text(json.dumps(train), encoding="utf-8")
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    aws_log = tmp_path / "aws-calls"
    aws = stub_bin / "aws"
    aws.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf "%s\\n" "$*" >>"${CANDIDATE_TEST_AWS_LOG}"\n'
        'if [[ "$1 $2 $3" != "s3 cp --no-progress" || "$4" != *"/release-train.json" ]]; then\n'
        '  echo "unexpected aws request" >&2\n'
        "  exit 91\n"
        "fi\n"
        'cp "${CANDIDATE_TEST_TRAIN}" "$5"\n',
        encoding="utf-8",
    )
    aws.chmod(0o755)
    git = stub_bin / "git"
    git.write_text('#!/usr/bin/env bash\necho "unexpected git call" >&2\nexit 92\n', encoding="utf-8")
    git.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "CANDIDATE_TEST_TRAIN": str(train_path),
        "CANDIDATE_TEST_AWS_LOG": str(aws_log),
        "GITHUB_ENV": str(tmp_path / "github-env"),
        "GITHUB_PATH": str(tmp_path / "github-path"),
        "RUNNER_TEMP": str(tmp_path / "runner-temp"),
        "GITHUB_REPOSITORY": "rapidsai/release-tracking",
        "GITHUB_SHA": "f" * 40,
        "RELEASE_CANDIDATE_BUCKET": "candidate-test",
        "RELEASE_CANDIDATE_TRAIN_PREFIX": "train-state",
        "RELEASE_CANDIDATE_TRAIN_SHA256": train["train_sha256"],
        "RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL": "false",
        "RELEASE_CANDIDATE_ARTIFACT_FAMILY": "container",
        "RELEASE_CANDIDATE_UNIT_ID": "container:rapids-docker",
        "RELEASE_CANDIDATE_PRODUCER_REPOSITORY": "rapidsai/docker",
        "RELEASE_CANDIDATE_PRODUCER_SHA": DOCKER_SHA,
        "RELEASE_CANDIDATE_IMPLEMENTATION_MODE": "direct",
        "RELEASE_CANDIDATE_SHARED_ACTIONS_REPOSITORY": "rapidsai/shared-actions",
        "RELEASE_CANDIDATE_SHARED_ACTIONS_REVISION": SHARED_ACTIONS,
        "RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY": "true",
        "RELEASE_CANDIDATE_ARCH": "",
        "RELEASE_CANDIDATE_CUDA_VERSION": "",
    }
    for name, value in overrides.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    process = subprocess.run(["/bin/bash", str(_SETUP)], env=env, check=False, capture_output=True, text=True)  # noqa: S603
    return process, aws_log, train_path


def _exports(tmp_path):
    lines = (tmp_path / "github-env").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines)


def test_train_inputs_only_exports_what_the_catalog_upload_needs_from_the_train_alone(tmp_path):
    process, aws_log, train_path = _run(tmp_path)

    assert process.returncode == 0, process.stderr  # noqa: S101
    exports = _exports(tmp_path)
    assert json.loads(exports["RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REVISIONS"]) == REVISIONS  # noqa: S101
    assert json.loads(exports["RELEASE_CANDIDATE_BUILD_IMPLEMENTATION_REPOSITORIES"]) == {  # noqa: S101
        "gha-tools": "rapidsai/gha-tools",
        "shared-actions": "rapidsai/shared-actions",
        "shared-workflows": "rapidsai/shared-workflows",
    }
    assert exports["RELEASE_CANDIDATE_GHA_TOOLS_REVISION"] == REVISIONS["gha-tools"]  # noqa: S101
    assert exports["RELEASE_CANDIDATE_TRAIN_SHA256"] == _train()["train_sha256"]  # noqa: S101
    assert exports["RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY"] == "true"  # noqa: S101
    # Nothing is installed, so there are no upstream inputs and no package channel or wheelhouse.
    assert "RELEASE_CANDIDATE_UPSTREAM_INPUTS" not in exports  # noqa: S101
    assert not [name for name in exports if "CONDA" in name or "PIP" in name or "UV_" in name]  # noqa: S101
    assert aws_log.read_text(encoding="utf-8").count("\n") == 1  # noqa: S101

    # The records are the ones full setup writes for this unit: same scripts, same train.
    expected_sources = tmp_path / "expected-sources.json"
    subprocess.run(  # noqa: S603
        [
            "/bin/bash",
            str(_SOURCE_INPUTS),
            *("--train", str(train_path), "--output", str(expected_sources)),
            *("--target-unit", "container:rapids-docker"),
        ],
        check=True,
    )
    sources = Path(exports["RELEASE_CANDIDATE_SOURCE_INPUTS"]).read_text(encoding="utf-8")
    assert json.loads(sources) == json.loads(expected_sources.read_text(encoding="utf-8"))  # noqa: S101
    expected_build = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(_ROW_KEY_INPUTS),
            *("build-inputs", "--train", str(train_path), "--source-inputs", str(expected_sources)),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    build = Path(exports["RELEASE_CANDIDATE_BUILD_INPUTS"]).read_text(encoding="utf-8")
    assert json.loads(build) == json.loads(expected_build)  # noqa: S101


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"RELEASE_CANDIDATE_ARCH": "amd64"}, "train-inputs-only setup takes no arch"),
        ({"RELEASE_CANDIDATE_CUDA_VERSION": "13.0"}, "train-inputs-only setup takes no cuda-version"),
        ({"RELEASE_CANDIDATE_PYTHON_VERSION": "3.12"}, "train-inputs-only setup takes no python-version"),
        ({"RELEASE_CANDIDATE_PREPARE_CONDA_CHANNEL": "true"}, "train-inputs-only setup prepares no Conda channel"),
        ({"RELEASE_CANDIDATE_ROW_ENTRYPOINT": "docker-images-build-release"}, "takes no row-entrypoint"),
        ({"RELEASE_CANDIDATE_ROW_IDENTITY": "row"}, "takes no row-identity"),
        ({"RELEASE_CANDIDATE_ROW_MATRIX": "{}"}, "takes no row-matrix"),
        ({"RELEASE_CANDIDATE_IMAGE_ROW": "{}"}, "takes no image-row"),
        ({"RELEASE_CANDIDATE_IMAGE_PREFLIGHT_FILE": "preflight.json"}, "takes no image-preflight-file"),
        ({"RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY": "yes"}, "RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY must be true or false"),
    ],
)
def test_train_inputs_only_refuses_row_inputs_before_any_request(tmp_path, override, message):
    process, aws_log, _ = _run(tmp_path, **override)

    assert process.returncode != 0  # noqa: S101
    assert message in process.stderr  # noqa: S101
    assert not aws_log.exists()  # noqa: S101
    assert not (tmp_path / "github-env").exists()  # noqa: S101


def test_train_inputs_only_still_checks_the_shared_actions_revision(tmp_path):
    process, _, _ = _run(tmp_path, RELEASE_CANDIDATE_SHARED_ACTIONS_REVISION="a" * 40)

    assert process.returncode != 0  # noqa: S101
    assert "shared-actions usage in rapidsai/release-tracking does not match the frozen release train" in (  # noqa: S101
        process.stderr
    )
    assert not (tmp_path / "github-env").exists()  # noqa: S101


def test_train_inputs_only_refuses_a_train_that_does_not_match_its_digest(tmp_path):
    process, _, _ = _run(tmp_path, RELEASE_CANDIDATE_TRAIN_SHA256="0" * 64)

    assert process.returncode != 0  # noqa: S101
    assert "stored release train does not match RELEASE_CANDIDATE_TRAIN_SHA256" in process.stderr  # noqa: S101
    assert not (tmp_path / "github-env").exists()  # noqa: S101


def test_a_row_without_the_mode_still_needs_its_arch_and_cuda_version(tmp_path):
    process, aws_log, _ = _run(tmp_path, RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY=None)

    assert process.returncode != 0  # noqa: S101
    assert "RELEASE_CANDIDATE_ARCH must be a non-empty single-line string" in process.stderr  # noqa: S101
    assert not aws_log.exists()  # noqa: S101


def test_the_action_forwards_train_inputs_only_and_no_longer_requires_arch_or_cuda():
    action = _ACTION.read_text(encoding="utf-8")

    assert "  train-inputs-only:" in action  # noqa: S101
    assert "RELEASE_CANDIDATE_TRAIN_INPUTS_ONLY: ${{ inputs.train-inputs-only }}" in action  # noqa: S101
    for name in ("arch", "cuda-version"):
        block = re.search(rf"^  {name}:\n((?:    .*\n)+)", action, re.MULTILINE).group(1)
        assert "required: true" not in block, name  # noqa: S101
