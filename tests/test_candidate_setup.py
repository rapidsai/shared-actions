# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

_SETUP = Path(__file__).parents[1] / "release-candidate-dependencies" / "setup.sh"


def test_candidate_conda_channels_exclude_public_rapids_and_nvidia_channels():
    setup = _SETUP.read_text()

    expected_contracts = (
        "candidate build rejected external Conda channel",
        "release train must contain the complete Conda bootstrap tool bundle",
        "bootstrap-channel/noarch/*",
        "rapidsai|rapidsai-nightly|nvidia|",
        "conda-forge|https://conda.anaconda.org/conda-forge|file://*|/*",
    )
    missing = [contract for contract in expected_contracts if contract not in setup]
    if missing:
        pytest.fail(f"candidate channel policy is incomplete: {missing}")


def test_candidate_conda_lock_selection_is_repository_scoped():
    setup = _SETUP.read_text()
    selector = (Path(__file__).parents[1] / "release-candidate-dependencies" / "select_conda_lock.py").read_text()

    expected_contracts = (
        'repository="${producer_repository#*/}"',
        '"${script_directory}/select_conda_lock.py"',
        'record["scope"].get("repository") == repository',
        "exactly one Conda lock for ",
    )
    combined = setup + selector
    missing = [contract for contract in expected_contracts if contract not in combined]
    if missing:
        pytest.fail(f"repository-scoped Conda lock selection is incomplete: {missing}")


def test_candidate_setup_exports_cache_policy_and_train_input_identity():
    setup = _SETUP.read_text()

    expected_contracts = (
        "candidate_build_policy.sccache",
        # The receipt digests and build policy go into the build inputs through the module the reuse plan shares.
        'row_key_inputs.py" build-inputs',
        "RELEASE_CANDIDATE_BUILD_INPUTS",
        "RAPIDS_RELEASE_CANDIDATE_SCCACHE",
    )
    missing = [contract for contract in expected_contracts if contract not in setup]
    if missing:
        pytest.fail(f"candidate build-input identity is incomplete: {missing}")


def test_candidate_archive_families_use_train_dependencies_and_frozen_sources():
    setup = _SETUP.read_text()

    expected_contracts = (
        '"container" ]]; then',
        "upstream_selection.py",
        "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}",
        "write_source_manifest.py",
        "RAPIDS_RELEASE_CANDIDATE_TRAIN_FILE",
        "RAPIDS_RELEASE_CANDIDATE_UNIT_VERSIONS",
        "RELEASE_CANDIDATE_SOURCE_MANIFEST",
        "RELEASE_CANDIDATE_UNIT_ID",
        'target_unit="${candidate_unit_id}"',
        "index-conda-channel.sh",
        "train declares a Conda dependency but prepare-conda-channel is false",
    )
    missing = [contract for contract in expected_contracts if contract not in setup]
    if missing:
        pytest.fail(f"candidate archive dependency contract is incomplete: {missing}")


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


def test_same_run_downloader_is_installed_by_candidate_dependency_setup():
    setup = _SETUP.read_text()
    if 'tail -n +2 "${script_directory}/download-from-candidate.sh"' not in setup:
        pytest.fail("candidate setup does not install the same-run downloader")
    if "printf 'producer_sha=%q\\n' \"${producer_sha}\"" not in setup:
        pytest.fail("candidate setup does not embed the producer SHA in the installed downloader")


def test_candidate_dependency_action_forwards_the_producer_sha():
    action = (Path(__file__).parents[1] / "release-candidate-dependencies" / "action.yml").read_text()
    if "  producer-sha:" not in action or "RELEASE_CANDIDATE_PRODUCER_SHA: ${{ inputs.producer-sha }}" not in action:
        pytest.fail("candidate dependency action does not forward producer-sha to setup")


def test_candidate_wheel_lock_lookup_passes_cuda_major():
    setup = (Path(__file__).parents[1] / "release-candidate-dependencies" / "wheel-constraint.sh").read_text()
    if '--cuda-major "${cuda_major}"' not in setup:
        pytest.fail("candidate wheel lock lookup must include the exact CUDA major")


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


def test_candidate_setup_selects_upstream_packages_with_the_shared_module():
    setup = _SETUP.read_text()
    call = setup.split('python3 "${script_directory}/upstream_selection.py"', maxsplit=1)
    if len(call) != 2:
        pytest.fail("candidate setup must select upstream packages with upstream_selection.py")
    arguments = call[1].split('>"${selected}"', maxsplit=1)[0]
    for argument in ('--arch "${RELEASE_CANDIDATE_ARCH}"', '--cuda-major "${cuda_major}"', "--python-version"):
        if argument not in arguments:
            pytest.fail(f"upstream selection is missing {argument}")
    # The module already dropped wheels the row can't install; downloads must not filter them a second way.
    downloader = (Path(__file__).parents[1] / "release-candidate-dependencies" / "download_upstream.py").read_text()
    if "select_wheel" in downloader:
        pytest.fail("wheel downloads must not be filtered again outside upstream_selection.py")


def test_setup_gives_the_downloader_and_upload_one_same_run_input_record():
    setup = (Path(__file__).parents[1] / "release-candidate-dependencies" / "setup.sh").read_text()
    assert ': >"${same_run_inputs}"' in setup
    assert "printf 'same_run_inputs=%q\\n' \"${same_run_inputs}\"" in setup
    assert "printf 'RELEASE_CANDIDATE_SAME_RUN_INPUTS=%s\\n' \"${same_run_inputs}\"" in setup


def test_candidate_setup_gives_uv_the_wheelhouse_and_constraints():
    # uv reads neither PIP_FIND_LINKS nor PIP_CONSTRAINT, so cudf's uv-built candidate wheels resolved nightly
    # libucxx-cu12 instead of the train's wheel (release run 46184996552).
    setup = _SETUP.read_text()

    expected_contracts = (
        "printf 'UV_CONSTRAINT=%s\\n' \"${wheel_constraint}\"",
        "printf 'UV_FIND_LINKS=%s\\n' \"${wheelhouse}${UV_FIND_LINKS:+,${UV_FIND_LINKS}}\"",
        "candidate wheelhouse path must not contain a comma or whitespace",
    )
    missing = [contract for contract in expected_contracts if contract not in setup]
    if missing:
        pytest.fail(f"candidate uv inputs are incomplete: {missing}")


def test_candidate_setup_constrains_the_build_tools_pip_installs():
    # pip 26.3.1 does not apply PIP_CONSTRAINT to an isolated build's tools, so dask-cuda's Python 3.12 wheel build took
    # the rpds-py locked for Python 3.14, which has no 3.12 wheel in the escrow (release run 52553831098).
    setup = _SETUP.read_text()

    block = setup.split('if [[ -n "${wheel_constraint}" ]]; then\n    printf', 1)[1].split("\n  fi\n", 1)[0]
    for variable in ("PIP_CONSTRAINT", "PIP_BUILD_CONSTRAINT", "UV_CONSTRAINT"):
        if f'{variable}=%s\\n\' "${{wheel_constraint}}"' not in block:
            pytest.fail(f"candidate builds do not set {variable}")
    if 'RAPIDS_PIP_EXE=%s\\n\' "${tools}/candidate-pip"' not in block:
        pytest.fail("rapids-pip-retry does not run the wrapper that drops the build constraint pip refuses")


def test_candidate_setup_takes_its_constraints_from_the_wheel_constraint_helper():
    setup = _SETUP.read_text()

    assert 'wheel_constraint="$(bash "${script_directory}/wheel-constraint.sh"' in setup
    assert 'if [[ "${RELEASE_CANDIDATE_ARTIFACT_FAMILY}" == "wheel" ]]; then\n  wheel_lock_record=' not in setup
