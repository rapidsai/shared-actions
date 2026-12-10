# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""release-candidate-dependencies starts the package escrow proxy only when asked, before any build step runs."""

from pathlib import Path

import yaml

ACTION = Path(__file__).parents[1] / "release-candidate-dependencies" / "action.yml"
DOCUMENT = yaml.safe_load(ACTION.read_text())
STEPS = DOCUMENT["runs"]["steps"]


def step(name_part):
    return next(item for item in STEPS if name_part in item.get("name", ""))


def test_escrow_inputs_are_optional_and_empty_by_default():
    for name in ("package-escrow-bucket", "package-escrow-region", "package-escrow-snapshot"):
        assert DOCUMENT["inputs"][name]["required"] is False
        assert DOCUMENT["inputs"][name]["default"] == ""
    assert DOCUMENT["inputs"]["package-escrow-channels"]["default"] == "conda-forge"


def test_escrow_step_runs_before_the_dependency_views_and_only_when_any_escrow_input_is_set():
    names = [item.get("name", "") for item in STEPS]
    escrow, views = names.index(step("package escrow")["name"]), names.index(step("Prepare private candidate")["name"])
    assert escrow < views
    condition = step("package escrow")["if"]
    for name in ("package-escrow-bucket", "package-escrow-region", "package-escrow-snapshot"):
        assert f"inputs.{name} != ''" in condition, "a partly configured escrow must fail loudly, not be skipped"
    assert " || " in condition


def test_escrow_step_passes_inputs_through_env_and_runs_the_sibling_start_script():
    escrow = step("package escrow")
    assert escrow["shell"] == "bash"
    assert escrow["env"]["SNAPSHOT"] == "${{ inputs.package-escrow-snapshot }}"
    assert escrow["env"]["BUCKET"] == "${{ inputs.package-escrow-bucket }}"
    assert escrow["env"]["REGION"] == "${{ inputs.package-escrow-region }}"
    assert "${{" not in escrow["run"], "inputs must reach the script as environment variables only"
    assert escrow["run"].strip().endswith("package-escrow-proxy/start.sh")
