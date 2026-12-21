# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""The image producer and controller share a versioned canonical fixture."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "release-candidate-dependencies/image_build_inputs.py"
SPEC = importlib.util.spec_from_file_location("image_build_inputs", SCRIPT)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("cannot import the image build-input descriptor")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_canonical_controller_fixture_matches_the_producer_descriptor():
    fixture = json.loads((ROOT / "tests/fixtures/image-build-inputs-v1.json").read_text())
    actual = MODULE.expected_image_build_inputs(fixture["train"], fixture["package"])
    if actual != fixture["descriptor"]:
        pytest.fail("producer descriptor differs from the canonical controller fixture")
    if MODULE.image_build_inputs_sha256(actual) != fixture["descriptor_sha256"]:
        pytest.fail("producer descriptor digest differs from the canonical controller fixture")


@pytest.mark.parametrize(
    "change",
    [
        lambda t: t["candidate_image_policy"].update(mode="ignore"),
        lambda t: t["candidate_image_policy"].update(refresh_key="../unsafe"),
        lambda t: t["build_implementation_revisions"].update({"gha-tools": "main"}),
        lambda t: t["source_revisions"].update({"ci-imgs": "main"}),
        lambda t: t["release_units"][0].update(dependencies=["conda:kvikio"]),
    ],
)
def test_invalid_or_unfrozen_declared_image_inputs_fail_closed(change):
    fixture = json.loads((ROOT / "tests/fixtures/image-build-inputs-v1.json").read_text())
    change(fixture["train"])
    with pytest.raises(ValueError):
        MODULE.expected_image_build_inputs(fixture["train"], fixture["package"])


def development(train):
    train = json.loads(json.dumps(train))
    train["candidate_build_policy"]["tooling_in_reuse_keys"] = False
    return train


def test_a_development_train_leaves_the_tooling_commits_out_of_the_image_descriptor():
    # Every package row's key holds its image digest, so images must stop rebuilding on a tooling change too, or the
    # development setting would save nothing.
    fixture = json.loads((ROOT / "tests/fixtures/image-build-inputs-v1.json").read_text())
    train = development(fixture["train"])
    descriptor = MODULE.expected_image_build_inputs(train, fixture["package"])
    assert descriptor["build_implementation_revisions"] == "excluded for development"  # noqa: S101
    assert descriptor["build_policy"] == {**fixture["train"]["candidate_build_policy"], "tooling_in_reuse_keys": False}  # noqa: S101
    train["build_implementation_revisions"]["shared-actions"] = "f" * 40
    moved = MODULE.expected_image_build_inputs(train, fixture["package"])
    assert MODULE.image_build_inputs_sha256(moved) == MODULE.image_build_inputs_sha256(descriptor)  # noqa: S101
    assert MODULE.image_build_inputs_sha256(descriptor) != fixture["descriptor_sha256"]  # noqa: S101
    assert MODULE.validate_image_build_inputs(descriptor) == descriptor  # noqa: S101


@pytest.mark.parametrize(
    "change",
    [
        # The placeholder only with the setting, and real commits only without it.
        lambda d: d["build_policy"].pop("tooling_in_reuse_keys"),
        lambda d: d.update(build_implementation_revisions={"gha-tools": "1" * 40}),
        lambda d: d["build_policy"].update(tooling_in_reuse_keys="no"),
        lambda d: d["build_policy"].update(other=True),
    ],
)
def test_an_inconsistent_development_descriptor_fails(change):
    fixture = json.loads((ROOT / "tests/fixtures/image-build-inputs-v1.json").read_text())
    descriptor = MODULE.expected_image_build_inputs(development(fixture["train"]), fixture["package"])
    change(descriptor)
    with pytest.raises(ValueError):
        MODULE.validate_image_build_inputs(descriptor)


def _catalog(platform, **entry):
    package = {
        "ecosystem": "container",
        "name": "docker.io/rapidsai/ci-conda",
        "version": "26.12",
        "build": "26.12-cuda12.9.2-rockylinux8-py3.12",
        "platform": platform,
    }
    return {"entries": [{"release_catalog_key": "container:ci-images", "package": package, **entry}]}


@pytest.mark.parametrize(
    ("platform", "kind"), [("linux/amd64", "image"), ("linux/arm64", "image"), ("linux/amd64+linux/arm64", "index")]
)
def test_the_upload_tells_a_ci_image_from_its_multi_arch_index(platform, kind):
    assert MODULE.catalog_kind(_catalog(platform)) == kind  # noqa: S101


@pytest.mark.parametrize(
    "catalog",
    [
        _catalog("linux/s390x"),
        {"entries": []},
        {"entries": [*_catalog("linux/amd64")["entries"], *_catalog("linux/amd64+linux/arm64")["entries"]]},
        {
            "entries": [
                {**_catalog("linux/amd64+linux/arm64")["entries"][0], "release_catalog_key": "container:rapids-docker"}
            ]
        },
        {"entries": [{"release_catalog_key": "container:ci-images"}]},
    ],
)
def test_any_other_ci_image_catalog_is_refused(catalog):
    with pytest.raises(ValueError, match="CI-image catalog entry"):
        MODULE.catalog_kind(catalog)


def test_an_index_never_gets_an_image_descriptor(tmp_path, monkeypatch):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps(_catalog("linux/amd64+linux/arm64")))
    output = tmp_path / "descriptor.json"
    monkeypatch.setattr(
        "sys.argv",
        ["image_build_inputs.py", "--train", str(catalog), "--catalog", str(catalog), "--output", str(output)],
    )
    with pytest.raises(ValueError, match="no image descriptor"):
        MODULE.main()
    assert not output.exists()  # noqa: S101


def test_the_upload_asks_for_the_kind_before_any_descriptor():
    upload = (ROOT / "release-catalog/upload-candidate-s3.sh").read_text()
    kind = upload.index("--print-kind")
    descriptor = upload.index('--train "${train_path}" --catalog "${entries_path}" --output')
    assert kind < descriptor  # noqa: S101
    assert 'if [[ "${image_catalog_kind}" == image ]]' in upload  # noqa: S101
