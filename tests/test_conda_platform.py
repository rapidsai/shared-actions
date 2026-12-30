# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("architecture", "platform"),
    [("amd64", "linux-64"), ("x86_64", "linux-64"), ("arm64", "linux-aarch64"), ("aarch64", "linux-aarch64")],
)
def test_candidate_conda_platform_normalizes_ci_architecture_names(architecture, platform):
    script = Path(__file__).parents[1] / "release-candidate-dependencies" / "platform.sh"
    # The command runs the repository-local helper with a fixed shell program.
    result = subprocess.run(
        ["/bin/bash", "-c", 'source "$1"; conda_platform_for_arch "$2"', "bash", str(script), architecture],
        check=True,
        capture_output=True,
        text=True,
    )

    if result.stdout.strip() != platform:
        pytest.fail(f"expected {architecture} to normalize to {platform}")


def test_candidate_conda_platform_rejects_unknown_architecture():
    script = Path(__file__).parents[1] / "release-candidate-dependencies" / "platform.sh"
    # The command runs the repository-local helper with a fixed shell program.
    result = subprocess.run(
        ["/bin/bash", "-c", 'source "$1"; conda_platform_for_arch "$2"', "bash", str(script), "not-an-arch"],
        check=False,
        capture_output=True,
        text=True,
    )

    if result.returncode == 0 or "unsupported candidate architecture" not in result.stderr:
        pytest.fail("unknown candidate architecture was accepted")
