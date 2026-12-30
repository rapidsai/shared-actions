# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Candidate Conda builds admit an external component's reviewed channel, and nothing else beyond conda-forge.

rapids-logger and rapids-cli release on their own schedule; a train records them as external components and its
locks pin their exact published releases from the rapidsai channel. Candidate rows otherwise drop rapidsai so a
public RAPIDS build can never stand in for a candidate one, which left those pinned packages unresolvable.
"""

import json
import subprocess
from pathlib import Path

import pytest


def _expect(condition: bool, message: str = "") -> None:
    if not condition:
        pytest.fail(message)


_DIRECTORY = Path(__file__).parents[1] / "release-candidate-dependencies"
_CHANNELS = _DIRECTORY / "external-conda-channels.sh"

LOGGER = {
    "version": "0.3.0",
    "conda_channel": "rapidsai",
    "conda_packages": ["rapids-logger"],
    "wheel_packages": ["rapids-logger"],
}


def _channels(tmp_path, train):
    path = tmp_path / "release-train.json"
    path.write_text(json.dumps(train))
    return subprocess.run(["/bin/bash", str(_CHANNELS), str(path)], capture_output=True, text=True, check=False)


@pytest.mark.parametrize(
    ("train", "expected"),
    [
        ({"external_components": {"rapids-logger": LOGGER}}, "rapidsai"),
        (
            {
                "external_components": {
                    "rapids-logger": LOGGER,
                    "rapids-cli": {**LOGGER, "conda_packages": ["rapids-cli"]},
                }
            },
            "rapidsai",
        ),
        ({"external_components": {"wheel-only": {**LOGGER, "conda_packages": []}}}, ""),
        ({"external_components": {}}, ""),
        ({}, ""),
    ],
)
def test_a_train_names_the_channels_its_external_components_come_from(tmp_path, train, expected):
    result = _channels(tmp_path, train)

    _expect(result.returncode == 0, result.stderr)
    _expect(result.stdout.strip() == expected)


@pytest.mark.parametrize(
    ("train", "message"),
    [
        (
            {"external_components": {"rapids-logger": {**LOGGER, "conda_channel": "rapidsai-nightly"}}},
            "rapidsai-nightly",
        ),
        ({"external_components": {"rapids-logger": {**LOGGER, "conda_channel": "nvidia"}}}, "nvidia"),
        ({"external_components": ["rapids-logger"]}, "object"),
    ],
)
def test_an_unreviewed_external_channel_is_refused(tmp_path, train, message):
    result = _channels(tmp_path, train)

    _expect(result.returncode != 0)
    _expect(message in result.stderr)
    _expect(result.stdout == "")
