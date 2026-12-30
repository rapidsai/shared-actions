# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

import hashlib
import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

_LOCK_SELECTOR = Path(__file__).parents[1] / "release-candidate-dependencies" / "select_lock.py"
_LOCK_SELECTOR_SPEC = importlib.util.spec_from_file_location("select_lock", _LOCK_SELECTOR)
if _LOCK_SELECTOR_SPEC is None or _LOCK_SELECTOR_SPEC.loader is None:
    raise RuntimeError(f"unable to load lock selector: {_LOCK_SELECTOR}")
_LOCK_SELECTOR_MODULE = importlib.util.module_from_spec(_LOCK_SELECTOR_SPEC)
_LOCK_SELECTOR_SPEC.loader.exec_module(_LOCK_SELECTOR_MODULE)


def test_wheel_lock_selector_requires_one_exact_matrix_scope():
    expected = {
        "path": "locks/wheel/x86_64-manylinux_2_28/python-3.14/requirements.txt",
        "sha256": "a" * 64,
    }
    receipt = {
        "wheel": [
            {
                **expected,
                "scope": {"platform": "x86_64-manylinux_2_28", "cuda": "13", "python": "3.14"},
            },
            {
                "path": "locks/wheel/x86_64-manylinux_2_28/cuda-12/python-3.14/requirements.txt",
                "sha256": "c" * 64,
                "scope": {"platform": "x86_64-manylinux_2_28", "cuda": "12", "python": "3.14"},
            },
            {
                "path": "locks/wheel/aarch64-manylinux_2_28/python-3.14/requirements.txt",
                "sha256": "b" * 64,
                "scope": {"platform": "aarch64-manylinux_2_28", "cuda": "13", "python": "3.14"},
            },
        ]
    }

    selected = _LOCK_SELECTOR_MODULE.select_wheel_lock(receipt, "x86_64-manylinux_2_28", "13", "3.14")

    if selected != expected:
        pytest.fail(f"wheel lock selector returned the wrong matrix lock: {selected}")


def test_wheel_lock_selector_requires_the_exact_cuda_scope():
    receipt = {
        "wheel": [
            {
                "path": "locks/wheel/x86_64-manylinux_2_28/cuda-12/python-3.14/requirements.txt",
                "sha256": "a" * 64,
                "scope": {"platform": "x86_64-manylinux_2_28", "cuda": "12", "python": "3.14"},
            }
        ]
    }

    with pytest.raises(ValueError, match=re.escape("CUDA 13, Python 3.14")):
        _LOCK_SELECTOR_MODULE.select_wheel_lock(receipt, "x86_64-manylinux_2_28", "13", "3.14")


def test_wheel_lock_selector_rejects_duplicate_exact_scopes():
    record = {
        "path": "locks/wheel/x86_64-manylinux_2_28/python-3.14/requirements.txt",
        "sha256": "a" * 64,
        "scope": {"platform": "x86_64-manylinux_2_28", "cuda": "13", "python": "3.14"},
    }
    with pytest.raises(ValueError, match="exactly one wheel lock"):
        _LOCK_SELECTOR_MODULE.select_wheel_lock({"wheel": [record, record]}, "x86_64-manylinux_2_28", "13", "3.14")


def test_wheel_lock_selector_rejects_missing_and_unsafe_records():
    with pytest.raises(ValueError, match="exactly one wheel lock"):
        _LOCK_SELECTOR_MODULE.select_wheel_lock({"wheel": []}, "x86_64-manylinux_2_28", "13", "3.14")
    with pytest.raises(ValueError, match="unsafe wheel lock path"):
        _LOCK_SELECTOR_MODULE.select_wheel_lock(
            {
                "wheel": [
                    {
                        "path": "../requirements.txt",
                        "sha256": "a" * 64,
                        "scope": {"platform": "x86_64-manylinux_2_28", "cuda": "13", "python": "3.14"},
                    }
                ]
            },
            "x86_64-manylinux_2_28",
            "13",
            "3.14",
        )


# cudf's Maven build installs cmake and ninja with uv in the ci-wheel image. gha-tools' rapids-init-uv refuses a
# candidate build without the train's constraints, and setup exported them only for wheel rows, so every cudf
# java-build row failed (release run 46461538619).
_WHEEL_CONSTRAINT = Path(__file__).parents[1] / "release-candidate-dependencies" / "wheel-constraint.sh"


def _run_wheel_constraint(tmp_path, family, python_version, *, lock_bytes=b"rmm-cu13==26.12.0\n", sha256=None):
    import os

    lock_path = "locks/wheel/x86_64-manylinux_2_28/cuda-13/python-3.12/requirements.txt"
    receipt = tmp_path / "locks-receipt.json"
    receipt.write_text(
        json.dumps(
            {
                "wheel": [
                    {
                        "path": lock_path,
                        "sha256": sha256 or hashlib.sha256(lock_bytes).hexdigest(),
                        "scope": {"platform": "x86_64-manylinux_2_28", "cuda": "13", "python": "3.12"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    stored = tmp_path / "stored-lock.txt"
    stored.write_bytes(lock_bytes)
    calls = tmp_path / "aws-calls"
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    aws = stub_bin / "aws"
    aws.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'printf "%s\\n" "$*" >> {calls}\n'
        f'if [[ "$1 $2 $3 $4" != "s3 cp --no-progress s3://bucket/train/inputs/{lock_path}" ]]; then exit 91; fi\n'
        f'cp {stored} "$5"\n'
        'echo "download: $4 to $5"\n',
        encoding="utf-8",
    )
    aws.chmod(0o755)
    destination = tmp_path / "wheel-constraints.txt"
    result = subprocess.run(
        [
            "/bin/bash",
            str(_WHEEL_CONSTRAINT),
            family,
            python_version,
            str(receipt),
            "x86_64-manylinux_2_28",
            "13",
            "s3://bucket/train",
            str(destination),
        ],
        env={**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}"},
        check=False,
        capture_output=True,
        text=True,
    )
    return result, destination, calls


@pytest.mark.parametrize("family", ["wheel", "maven"])
def test_wheel_and_maven_rows_with_python_get_the_trains_wheel_lock_as_constraints(tmp_path, family):
    result, destination, _calls = _run_wheel_constraint(tmp_path, family, "3.12")

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{destination}\n"
    assert destination.read_bytes() == b"rmm-cu13==26.12.0\n"


@pytest.mark.parametrize(("family", "python_version"), [("conda", "3.12"), ("container", ""), ("maven", "")])
def test_rows_that_resolve_no_python_packages_get_no_constraints(tmp_path, family, python_version):
    result, destination, calls = _run_wheel_constraint(tmp_path, family, python_version)

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert not destination.exists()
    assert not calls.exists()


def test_a_wheel_row_without_a_python_version_fails_before_downloading(tmp_path):
    result, destination, calls = _run_wheel_constraint(tmp_path, "wheel", "")

    assert result.returncode != 0
    assert "wheel rows need a Python version" in result.stderr
    assert not destination.exists()
    assert not calls.exists()


def test_a_stored_lock_that_does_not_match_the_train_fails_and_prints_no_path(tmp_path):
    result, _destination, _calls = _run_wheel_constraint(tmp_path, "maven", "3.12", sha256="0" * 64)

    assert result.returncode != 0
    assert "stored wheel lock does not match the release train" in result.stderr
    assert result.stdout == ""


def test_a_maven_row_whose_python_has_no_wheel_lock_fails(tmp_path):
    result, destination, _calls = _run_wheel_constraint(tmp_path, "maven", "3.13")

    assert result.returncode != 0
    assert "Python 3.13" in result.stderr
    assert not destination.exists()
