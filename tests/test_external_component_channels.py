# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Candidate Conda builds admit an external component's reviewed channel, and nothing else beyond conda-forge.

rapids-logger and rapids-cli release on their own schedule; a train records them as external components and its
locks pin their exact published releases from the rapidsai channel. Candidate rows otherwise drop rapidsai so a
public RAPIDS build can never stand in for a candidate one, which left those pinned packages unresolvable.
"""

import json
import re
import subprocess
from pathlib import Path

import pytest


def _expect(condition: bool, message: str = "") -> None:
    if not condition:
        pytest.fail(message)


_DIRECTORY = Path(__file__).parents[1] / "release-candidate-dependencies"
_SETUP = _DIRECTORY / "setup.sh"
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


def _wrapper(tmp_path) -> Path:
    match = re.search(
        r"cat >\"\$\{tools\}/rapids-rattler-channel-string\" <<'EOF'\n(.*?)\nEOF\n", _SETUP.read_text(), re.S
    )
    if match is None:
        pytest.fail("setup.sh no longer writes the rapids-rattler-channel-string wrapper")
    wrapper = tmp_path / "rapids-rattler-channel-string"
    wrapper.write_text(match.group(1) + "\n")
    original = tmp_path / "original-rapids-rattler-channel-string"
    # The gha-tools helper as candidates see it: prepended channels, the public RAPIDS channel, then conda-forge.
    original.write_text(
        'RATTLER_CHANNELS=()\nfor c in "${RAPIDS_PREPENDED_CONDA_CHANNELS[@]}"; do [[ -n "$c" ]] && '
        'RATTLER_CHANNELS+=(--channel "$c"); done\nRATTLER_CHANNELS+=(--channel rapidsai --channel conda-forge)\n'
    )
    return wrapper


def _rattler_channels(tmp_path, external):
    wrapper = _wrapper(tmp_path)
    environment = {
        "PATH": "/usr/bin:/bin",
        "RAPIDS_RELEASE_CANDIDATE_CONDA_CHANNEL": "/candidate-channel",
        "RAPIDS_RELEASE_CANDIDATE_ORIGINAL_RATTLER_CHANNEL_STRING": str(
            tmp_path / "original-rapids-rattler-channel-string"
        ),
    }
    if external is not None:
        environment["RAPIDS_RELEASE_CANDIDATE_EXTERNAL_CONDA_CHANNELS"] = external
    return subprocess.run(
        ["/bin/bash", "-c", f'source "{wrapper}" && printf "%s\\n" "${{RATTLER_CHANNELS[@]}}"'],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


def test_candidate_channels_drop_public_rapids_without_external_components(tmp_path):
    result = _rattler_channels(tmp_path, None)

    _expect(result.returncode == 0, result.stderr)
    _expect(result.stdout.split() == ["--channel", "/candidate-channel", "--channel", "conda-forge"])


def test_candidate_channels_add_the_external_channel_after_conda_forge(tmp_path):
    result = _rattler_channels(tmp_path, "rapidsai")

    _expect(result.returncode == 0, result.stderr)
    _expect(
        result.stdout.split()
        == [
            "--channel",
            "/candidate-channel",
            "--channel",
            "conda-forge",
            "--channel",
            "rapidsai",
        ],
        result.stdout,
    )


@pytest.mark.parametrize("external", ["rapidsai-nightly", "rapidsai nvidia", "https://example.invalid/channel"])
def test_candidate_channels_refuse_an_unreviewed_external_channel(tmp_path, external):
    result = _rattler_channels(tmp_path, external)

    _expect(result.returncode != 0)
    _expect("external component Conda channel" in result.stderr)
    _expect(result.stdout == "")


def test_setup_exports_the_trains_external_channels_for_the_wrapper():
    setup = _SETUP.read_text()

    _expect('"${script_directory}/external-conda-channels.sh" "${workspace}/release-train.json"' in setup)
    _expect("printf 'RAPIDS_RELEASE_CANDIDATE_EXTERNAL_CONDA_CHANNELS=%s\\n' \"${external_conda_channels}\"" in setup)
