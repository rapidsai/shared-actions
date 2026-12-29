# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""pip refuses a build constraint for a build without isolation, so every KvikIO C++ wheel failed (run 52566695600)."""

import os
import subprocess
from pathlib import Path

import pytest

_WRAPPER = Path(__file__).parents[1] / "release-candidate-dependencies" / "pip.sh"
_WHEEL = ["wheel", "-w", "dist dir", "."]


def _run(tmp_path, arguments, *, exit_code=0, **environment):
    tools = tmp_path / "bin"
    tools.mkdir()
    python = tools / "python"
    python.write_text(
        '#!/bin/bash\nprintf "%s\\n" "build=${PIP_BUILD_CONSTRAINT-unset}" "pip=${PIP_CONSTRAINT-unset}" "$@"\n'
        f"exit {exit_code}\n"
    )
    python.chmod(0o755)
    result = subprocess.run(  # noqa: S603  # nosec B603, B607 -- the reviewed wrapper with a stub python
        ["bash", str(_WRAPPER), *arguments],  # noqa: S607
        env={
            "PATH": f"{tools}:{os.environ['PATH']}",
            "PIP_CONSTRAINT": "lock.txt",
            "PIP_BUILD_CONSTRAINT": "lock.txt",
            **environment,
        },
        text=True,
        capture_output=True,
        check=False,
    )
    return result.returncode, result.stdout.splitlines()


@pytest.mark.parametrize("value", [None, "", "1", "true"])
def test_an_isolated_build_keeps_the_build_constraint(tmp_path, value):
    environment = {} if value is None else {"PIP_NO_BUILD_ISOLATION": value}

    code, lines = _run(tmp_path, _WHEEL, **environment)

    if code or lines != ["build=lock.txt", "pip=lock.txt", "-m", "pip", *_WHEEL]:
        pytest.fail(f"an isolated build lost its constraint: {code} {lines}")


@pytest.mark.parametrize("value", ["0", "false", "No", "OFF", "f", "n"])
def test_isolation_turned_off_by_environment_drops_only_the_build_constraint(tmp_path, value):
    code, lines = _run(tmp_path, _WHEEL, PIP_NO_BUILD_ISOLATION=value)

    if code or lines != ["build=unset", "pip=lock.txt", "-m", "pip", *_WHEEL]:
        pytest.fail(f"pip would refuse this build: {code} {lines}")


def test_isolation_turned_off_by_argument_drops_only_the_build_constraint(tmp_path):
    arguments = [*_WHEEL, "--no-build-isolation"]

    code, lines = _run(tmp_path, arguments)

    if code or lines != ["build=unset", "pip=lock.txt", "-m", "pip", *arguments]:
        pytest.fail(f"pip would refuse this build: {code} {lines}")


def test_pips_exit_code_is_kept(tmp_path):
    code, _ = _run(tmp_path, _WHEEL, exit_code=7)

    if code != 7:
        pytest.fail(f"pip's failure became {code}")
