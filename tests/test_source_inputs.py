# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

import json
import subprocess
from pathlib import Path

import pytest

_SOURCE_INPUTS = Path(__file__).parents[1] / "release-candidate-dependencies" / "write-source-inputs.sh"


def test_source_inputs_follow_recursive_source_dependencies_and_frozen_build_tools(tmp_path):
    train = {
        "release_units": [
            {"id": "conda:app", "artifact_family": "conda", "dependencies": ["source:app"]},
            {
                "id": "source:app",
                "artifact_family": "source",
                "repository": "app",
                "source_revision": "a" * 40,
                "dependencies": ["source:library"],
            },
            {"id": "source:library", "artifact_family": "source", "repository": "library", "source_revision": "b" * 40},
        ],
        "source_revisions": {"app": "a" * 40, "library": "b" * 40},
        "github_repositories": {"app": "rapidsai/app", "library": "rapidsai/library"},
        "build_tool_revisions": {
            "dependency-file-generator": "c" * 40,
            "rapids-build-backend": "d" * 40,
            "rapids-cmake": "e" * 40,
        },
    }
    train_path = tmp_path / "release-train.json"
    output_path = tmp_path / "source-inputs.json"
    train_path.write_text(json.dumps(train), encoding="utf-8")

    subprocess.run(
        [
            "/bin/bash",
            str(_SOURCE_INPUTS),
            "--train",
            str(train_path),
            "--output",
            str(output_path),
            "--target-unit",
            "conda:app",
        ],
        check=True,
    )
    result = json.loads(output_path.read_text(encoding="utf-8"))
    assert result == {
        "schema_version": 1,
        "sources": {
            "app": {"repository": "rapidsai/app", "revision": "a" * 40},
            "library": {"repository": "rapidsai/library", "revision": "b" * 40},
        },
        "build_tools": {
            "dependency-file-generator": {"repository": "rapidsai/dependency-file-generator", "revision": "c" * 40},
            "rapids-build-backend": {"repository": "rapidsai/rapids-build-backend", "revision": "d" * 40},
            "rapids-cmake": {"repository": "rapidsai/rapids-cmake", "revision": "e" * 40},
        },
    }

    train["source_revisions"]["library"] = "f" * 40
    train["release_units"][2]["source_revision"] = "f" * 40
    train_path.write_text(json.dumps(train), encoding="utf-8")
    result_process = subprocess.run(
        [
            "/bin/bash",
            str(_SOURCE_INPUTS),
            "--train",
            str(train_path),
            "--output",
            str(output_path),
            "--target-unit",
            "conda:app",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result_process.returncode == 0
    assert json.loads(output_path.read_text(encoding="utf-8"))["sources"]["library"]["revision"] == "f" * 40

    train["release_units"][0]["dependencies"] = ["source:missing"]
    train_path.write_text(json.dumps(train), encoding="utf-8")
    with pytest.raises(subprocess.CalledProcessError):
        subprocess.run(
            [
                "/bin/bash",
                str(_SOURCE_INPUTS),
                "--train",
                str(train_path),
                "--output",
                str(output_path),
                "--target-unit",
                "conda:app",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
