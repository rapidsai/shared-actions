# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""The build inputs and upstream inputs a row's reuse key hashes, shared by dependency setup and the reuse plan."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_DIRECTORY = Path(__file__).parents[1] / "release-candidate-dependencies"
_SCRIPT = _DIRECTORY / "row_key_inputs.py"
_SPEC = importlib.util.spec_from_file_location("row_key_inputs", _SCRIPT)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError(f"unable to load {_SCRIPT}")
inputs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(inputs)

# setup.sh's programs before they moved into row_key_inputs.py, verbatim.
BUILD_INPUTS_JQ = """{schema_version: 1,
    train_inputs: {
      lock_receipt_sha256: $lock_receipt_sha256,
      variant_receipt_sha256: $variant_receipt_sha256
    },
    build_policy: {sccache: $sccache},
    build_implementation_repositories: $build_implementation_repositories,
    source_inputs: $source_inputs}"""
UPSTREAM_JQ = """{schema_version: 1,
    dependencies: (unique_by([.release_catalog_key, .artifact_key, .path, .sha256])
      | sort_by(.release_catalog_key, .artifact_key, .path, .sha256))}"""
REPOSITORIES = {
    "gha-tools": "rapidsai/gha-tools",
    "shared-actions": "rapidsai/shared-actions",
    "shared-workflows": "rapidsai/shared-workflows",
}
TRAIN = {
    "input_receipts": {
        "locks": {"path": "locks/index.json", "sha256": "1" * 64},
        "variants": {"path": "variants/collection.json", "sha256": "2" * 64},
    },
    "candidate_build_policy": {"sccache": True},
    "build_implementation_repositories": REPOSITORIES,
    "release_version": "26.12",
    "version_contract": {
        "source_tag": "v26.12.00",
        "package_versions": {"conda": "26.12.00", "wheel": "26.12.0"},
        "unit_package_versions": {"conda:ucxx": "0.53", "wheel:ucxx": "0.53"},
    },
}
VERSIONS = {
    "release_version": "26.12",
    "package_versions": {"conda": "26.12.00", "wheel": "26.12.0"},
    "unit_package_versions": {"conda:ucxx": "0.53", "wheel:ucxx": "0.53"},
}
SOURCE_INPUTS = {"schema_version": 1, "sources": {"kvikio": "a" * 40}, "build_tools": {"rapids-cmake": "b" * 40}}


def _jq(*arguments, stdin=None):
    jq = shutil.which("jq")
    if jq is None:
        pytest.skip("jq is not installed")
    result = subprocess.run([jq, *arguments], input=stdin, capture_output=True, text=True, check=True)  # noqa: S603
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    "train",
    [
        TRAIN,
        {**TRAIN, "candidate_build_policy": {"sccache": False}},
        # Older trains name no repositories; setup defaulted to rapidsai's.
        {key: value for key, value in TRAIN.items() if key != "build_implementation_repositories"},
    ],
)
def test_build_inputs_match_the_setup_jq_they_replace(train):
    expected = _jq(
        "-cnS",
        "--arg",
        "lock_receipt_sha256",
        train["input_receipts"]["locks"]["sha256"],
        "--arg",
        "variant_receipt_sha256",
        train["input_receipts"]["variants"]["sha256"],
        "--argjson",
        "build_implementation_repositories",
        json.dumps(train.get("build_implementation_repositories", REPOSITORIES)),
        "--argjson",
        "source_inputs",
        json.dumps(SOURCE_INPUTS),
        "--argjson",
        "sccache",
        json.dumps(train["candidate_build_policy"]["sccache"]),
        BUILD_INPUTS_JQ,
    )
    # setup.sh's program predates the versions, which are tested on their own below.
    found = inputs.build_inputs(train, SOURCE_INPUTS)
    assert found.pop("versions") == VERSIONS  # noqa: S101
    assert found == expected  # noqa: S101


def test_build_inputs_hold_the_versions_setup_gives_the_build():
    # setup.sh exports exactly these to the row (RAPIDS_RELEASE_CANDIDATE_VERSION and _UNIT_VERSIONS), and the row's
    # own unit version (RAPIDS_RELEASE_CANDIDATE_UNIT_VERSION) is selected from them. The contract's source tag is not
    # given to the build, so it is not keyed.
    assert inputs.build_inputs(TRAIN, SOURCE_INPUTS)["versions"] == VERSIONS  # noqa: S101
    # A train with no contract builds only units without a frozen version, as setup allows.
    bare = {key: value for key, value in TRAIN.items() if key != "version_contract"}
    assert inputs.build_inputs(bare, SOURCE_INPUTS)["versions"] == {  # noqa: S101
        "release_version": "26.12",
        "package_versions": {},
        "unit_package_versions": {},
    }


@pytest.mark.parametrize(
    "change",
    [
        # Alpha to final on the same commits changes only the versions the packages are stamped with.
        {"package_versions": {"conda": "26.12.01", "wheel": "26.12.1"}},
        {"unit_package_versions": {"conda:ucxx": "0.54", "wheel:ucxx": "0.53"}},
        {"unit_package_versions": {"conda:ucxx": "0.53", "wheel:ucxx": "0.53", "wheel:kvikio": "26.12.1"}},
    ],
)
def test_a_version_only_change_changes_the_build_inputs(change):
    changed = {**TRAIN, "version_contract": {**TRAIN["version_contract"], **change}}
    assert inputs.build_inputs(changed, SOURCE_INPUTS) != inputs.build_inputs(TRAIN, SOURCE_INPUTS)  # noqa: S101
    assert inputs.build_inputs({**TRAIN, "release_version": "27.02"}, SOURCE_INPUTS) != inputs.build_inputs(  # noqa: S101
        TRAIN, SOURCE_INPUTS
    )


@pytest.mark.parametrize(
    "change",
    [
        {"release_version": None},
        {"release_version": "26.12.00"},
        {"version_contract": []},
        {"version_contract": {"package_versions": []}},
        {"version_contract": {"package_versions": {"conda": ""}}},
        {"version_contract": {"unit_package_versions": {"conda:ucxx": 53}}},
    ],
)
def test_build_inputs_reject_versions_setup_rejects(change):
    train = {key: value for key, value in {**TRAIN, **change}.items() if value is not None}
    with pytest.raises(ValueError, match=r"version"):
        inputs.build_inputs(train, SOURCE_INPUTS)


@pytest.mark.parametrize(
    "change",
    [
        {"input_receipts": {"locks": {"sha256": "1" * 64}}},
        {"input_receipts": {**TRAIN["input_receipts"], "locks": {"path": "l", "sha256": "xyz"}}},
        {"candidate_build_policy": {"sccache": "yes"}},
        {"candidate_build_policy": None},
        {"build_implementation_repositories": {**REPOSITORIES, "extra": "rapidsai/extra"}},
        {"build_implementation_repositories": {**REPOSITORIES, "gha-tools": "someone/else"}},
    ],
)
def test_build_inputs_reject_what_setup_rejected(change):
    with pytest.raises(ValueError, match=r"."):
        inputs.build_inputs({**TRAIN, **change}, SOURCE_INPUTS)


def selected(key, artifact, path, sha256, *, repository="rapidsai/logger", digest="3"):
    return {
        "release_catalog_key": key,
        "source": {"repository": repository, "sha": "c" * 40},
        "artifact_key": f"artifacts/logger/{artifact * 64}",
        "producer_build_input_digest": digest * 64,
        "path": path,
        "package": {"name": path.split("/")[-1]},
        "sha256": sha256 * 64,
    }


SELECTED = [
    selected("conda:logger", "9", "noarch/b.conda", "5"),
    selected("conda:logger", "1", "linux-64/a.conda", "4"),
    selected("conda:logger", "1", "linux-64/a.conda", "4"),
    selected("conda:alpha", "2", "noarch/c.conda", "6", repository="rapidsai/alpha", digest="7"),
]


def _resolved(item):
    """What setup's record_resolved_input wrote for one downloaded selection."""
    return {
        "artifact_key": item["artifact_key"],
        "path": item["path"],
        "release_catalog_key": item["release_catalog_key"],
        "producer": {
            "repository": item["source"]["repository"],
            "sha": item["source"]["sha"],
            "build_input_digest": item["producer_build_input_digest"],
        },
        "sha256": item["sha256"],
        "package": item["package"],
    }


def test_upstream_document_matches_the_setup_jq_it_replaces():
    expected = _jq("-sS", UPSTREAM_JQ, stdin="\n".join(json.dumps(_resolved(item)) for item in SELECTED))
    assert inputs.upstream_document(SELECTED) == expected  # noqa: S101


def test_an_empty_selection_is_an_empty_upstream_document():
    assert inputs.upstream_document([]) == {"schema_version": 1, "dependencies": []}  # noqa: S101


def test_cli_writes_both_documents(tmp_path):
    (tmp_path / "train.json").write_text(json.dumps(TRAIN))
    (tmp_path / "source.json").write_text(json.dumps(SOURCE_INPUTS))
    (tmp_path / "selected.json").write_text(json.dumps(SELECTED))
    for arguments, expected in (
        (
            ["build-inputs", "--train", str(tmp_path / "train.json"), "--source-inputs", str(tmp_path / "source.json")],
            inputs.build_inputs(TRAIN, SOURCE_INPUTS),
        ),
        (["upstream", "--selected", str(tmp_path / "selected.json")], inputs.upstream_document(SELECTED)),
        # The uploader checks a row's recorded versions against these.
        (["versions", "--train", str(tmp_path / "train.json")], VERSIONS),
    ):
        result = subprocess.run(  # noqa: S603
            [sys.executable, str(_SCRIPT), *arguments], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stderr  # noqa: S101
        assert json.loads(result.stdout) == expected  # noqa: S101


DEVELOPMENT = {**TRAIN, "candidate_build_policy": {"sccache": True, "tooling_in_reuse_keys": False}}


def test_a_development_train_says_so_in_its_build_inputs():
    # Leaving tooling out of reuse keys (a per-release development setting) must give keys no normal train can have.
    assert inputs.build_inputs(DEVELOPMENT, SOURCE_INPUTS)["build_policy"] == {  # noqa: S101
        "sccache": True,
        "tooling_in_reuse_keys": False,
    }
    normal = {**TRAIN, "candidate_build_policy": {"sccache": True, "tooling_in_reuse_keys": True}}
    # The normal setting changes nothing, so every existing key stays as it is.
    assert inputs.build_inputs(normal, SOURCE_INPUTS) == inputs.build_inputs(TRAIN, SOURCE_INPUTS)  # noqa: S101


@pytest.mark.parametrize(
    "policy",
    [{"sccache": True, "tooling_in_reuse_keys": "no"}, {"sccache": True, "unknown": True}],
)
def test_a_build_policy_setting_that_is_unknown_or_not_boolean_fails(policy):
    with pytest.raises(ValueError, match=r"."):
        inputs.build_inputs({**TRAIN, "candidate_build_policy": policy}, SOURCE_INPUTS)


IMAGE_ROW = {
    "ARCH": "arm64",
    "IMAGE_REPO": "ci-wheel",
    "IMAGE_NAME": "rapidsai/ci-wheel:26.12-cuda13.4.3-rockylinux8-py3.12",
    "CUDA_VER": "13.4.3",
    "PYTHON_VER": "3.12",
}
IMAGE_KEY = "ci-wheel:26.12-cuda13.4.3-rockylinux8-py3.12-arm64"
BASE = "docker.io/nvidia/cuda:13.4.3-devel-rockylinux8@sha256:" + "e" * 64
IMAGE_TRAIN = {**TRAIN, "candidate_image_bases": {IMAGE_KEY: {"BASE_IMAGE": BASE}}}


def test_an_image_key_is_the_image_maps():
    assert inputs.image_key(IMAGE_ROW) == IMAGE_KEY  # noqa: S101


@pytest.mark.parametrize(
    "change",
    [{"IMAGE_REPO": "citestwheel"}, {"ARCH": "ppc64le"}, {"IMAGE_NAME": "rapidsai/ci-conda:26.12"}, {"IMAGE_NAME": 1}],
)
def test_an_image_row_that_names_no_candidate_image_fails(change):
    with pytest.raises(ValueError, match=r"."):
        inputs.image_key({**IMAGE_ROW, **change})


def test_image_inputs_are_its_bases_refresh_generation_policy_and_tooling_repositories():
    assert inputs.image_inputs(IMAGE_TRAIN, IMAGE_ROW) == {  # noqa: S101
        "schema_version": 1,
        "base_images": {"BASE_IMAGE": BASE},
        "refresh_key": "",
        "build_policy": {"sccache": True},
        "build_implementation_repositories": REPOSITORIES,
    }
    refreshed = {**IMAGE_TRAIN, "candidate_image_policy": {"schema_version": 1, "mode": "retain", "refresh_key": "r2"}}
    assert inputs.image_inputs(refreshed, IMAGE_ROW)["refresh_key"] == "r2"  # noqa: S101
    # Not the package locks or variants: the image consumes neither, so a lock change keeps every image.
    relocked = {**IMAGE_TRAIN, "input_receipts": {**TRAIN["input_receipts"], "locks": {"sha256": "9" * 64}}}
    assert inputs.image_inputs(relocked, IMAGE_ROW) == inputs.image_inputs(IMAGE_TRAIN, IMAGE_ROW)  # noqa: S101


def test_a_train_without_base_digests_has_no_image_inputs():
    assert inputs.image_inputs(TRAIN, IMAGE_ROW) is None  # noqa: S101


@pytest.mark.parametrize(
    "bases",
    [
        {},
        {IMAGE_KEY: {}},
        {IMAGE_KEY: {"BASE_IMAGE": "docker.io/nvidia/cuda:13.4.3-devel-rockylinux8"}},
        {IMAGE_KEY: {"BASE_IMAGE": "ghcr.io/x/y:z@sha256:" + "e" * 64}},
        {"ci-wheel:other-arm64": {"BASE_IMAGE": BASE}},
    ],
)
def test_bases_missing_or_not_pinned_by_digest_fail(bases):
    with pytest.raises(ValueError, match=r"."):
        inputs.image_inputs({**TRAIN, "candidate_image_bases": bases}, IMAGE_ROW)


def test_image_refresh_is_the_trains_image_policy():
    assert inputs.image_refresh(TRAIN) is False  # noqa: S101
    policy = {"schema_version": 1, "mode": "refresh", "refresh_key": ""}
    assert inputs.image_refresh({**TRAIN, "candidate_image_policy": policy}) is True  # noqa: S101


@pytest.mark.parametrize(("train", "expected"), [(IMAGE_TRAIN, True), (TRAIN, False)])
def test_cli_prints_image_inputs_or_nothing(tmp_path, train, expected):
    (tmp_path / "train.json").write_text(json.dumps(train))
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(_SCRIPT),
            "image-inputs",
            "--train",
            str(tmp_path / "train.json"),
            "--image-row",
            json.dumps(IMAGE_ROW),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr  # noqa: S101
    assert (json.loads(result.stdout) if expected else result.stdout) == (  # noqa: S101
        inputs.image_inputs(train, IMAGE_ROW) if expected else ""
    )


SHARED_FIXTURE = Path(__file__).parent / "fixtures" / "reuse-build-inputs-v1.json"


@pytest.mark.parametrize(
    "case", json.loads(SHARED_FIXTURE.read_text())["cases"], ids=lambda case: "+".join(case["target_units"])
)
def test_build_inputs_match_the_release_scripts_reuse_digest(tmp_path, case):
    # release-scripts' s3_reuse.py recomputes these build inputs to find reusable build records; its test suite holds a
    # verbatim copy of this fixture, so both repositories pin the same digest for the same train and units.
    if shutil.which("jq") is None:
        pytest.skip("jq is not installed")
    train = json.loads(SHARED_FIXTURE.read_text())["train"]
    (tmp_path / "train.json").write_text(json.dumps(train))
    arguments = []
    for unit in case["target_units"]:
        arguments += ["--target-unit", unit]
    subprocess.run(  # noqa: S603
        [
            shutil.which("bash") or "bash",
            str(_DIRECTORY / "write-source-inputs.sh"),
            "--train",
            str(tmp_path / "train.json"),
            "--output",
            str(tmp_path / "source-inputs.json"),
            *arguments,
        ],
        check=True,
    )
    found = inputs.build_inputs(train, json.loads((tmp_path / "source-inputs.json").read_text()))
    canonical = json.dumps(found, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    assert hashlib.sha256(canonical).hexdigest() == case["build_inputs_sha256"]  # noqa: S101


# Per-row locks. Release run 49716246251 (train 99146d05): upgrading the release platform relocked the train, the
# rebuilt bootstrap tools and a pyparsing release changed the train-wide locks receipt, and every package row of every
# repository lost its key. A row's key now holds only the lock records that row reads.
def _conda_lock(repository, platform, cuda, environment, sha):
    return {
        "scope": {"repository": repository, "platform": platform, "cuda": cuda, "environment": environment},
        "path": f"locks/conda/{platform}/cuda-{cuda}/{repository}/{environment}-constraints.txt",
        "sha256": sha * 64,
        "closure_path": f"locks/conda/{platform}/cuda-{cuda}/{repository}/{environment}-closure.json",
        "closure_sha256": sha * 64,
    }


def _wheel_lock(platform, cuda, python, sha):
    return {
        "scope": {"platform": platform, "cuda": cuda, "python": python},
        "path": f"locks/wheel/{platform}/cuda-{cuda}/python-{python}/requirements.txt",
        "sha256": sha * 64,
    }


def _bootstrap(package, sha):
    return {"package": package, "path": f"bootstrap-channel/noarch/{package}-1.0-py_0.conda", "sha256": sha * 64}


def locks_receipt(**changes):
    receipt = {
        "schema_version": 6,
        "sha256": "0" * 64,
        "release_blockers": [],
        "bootstrap_conda": [
            _bootstrap("rapids-dependency-file-generator", "a"),
            _bootstrap("rapids-build-backend", "b"),
        ],
        "conda": [
            _conda_lock(repository, platform, cuda, environment, "c")
            for repository in ("kvikio", "cudf")
            for platform in ("linux-64", "linux-aarch64")
            for cuda in ("12", "13")
            for environment in ("build", "host")
        ],
        "wheel": [
            _wheel_lock(platform, cuda, python, "d")
            for platform in ("x86_64-manylinux_2_28", "aarch64-manylinux_2_28")
            for cuda in ("12", "13")
            for python in ("3.12", "3.13")
        ],
    }
    receipt.update(changes)
    return receipt


def _row(family="conda", **changes):
    row = {
        "repository": "rapidsai/kvikio",
        "family": family,
        "arch": "amd64",
        "cuda_version": "12.9.2",
        "python_version": "3.12",
    }
    row.update(changes)
    return row


def _replace(receipt, section, match, **fields):
    for record in receipt[section]:
        if match(record):
            record.update(fields)
    return receipt


def test_a_conda_row_holds_the_bootstrap_tools_and_its_own_conda_locks():
    locks = inputs.row_locks(locks_receipt(), **_row())

    assert [record["package"] for record in locks["bootstrap_conda"]] == [  # noqa: S101
        "rapids-build-backend",
        "rapids-dependency-file-generator",
    ]
    assert [record["scope"] for record in locks["conda"]] == [  # noqa: S101
        {"repository": "kvikio", "platform": "linux-64", "cuda": "12", "environment": environment}
        for environment in ("build", "host")
    ]
    assert locks["wheel"] == []  # noqa: S101


def test_a_conda_row_key_holds_its_recipe_test_lock_so_a_changed_test_environment_rebuilds_it():
    # release-scripts #279 locks the environments recipe tests install (release run 50539268851 failed
    # rapids-dask-dependency's test on pytest); the next plan refused the receipt (run 50544097709).
    receipt = locks_receipt()
    receipt["conda"].append(_conda_lock("kvikio", "linux-64", "12", "test", "e"))

    locks = inputs.row_locks(receipt, **_row())

    assert [record["scope"]["environment"] for record in locks["conda"]] == ["build", "host", "test"]  # noqa: S101
    changed = _replace(
        json.loads(json.dumps(receipt)),
        "conda",
        lambda record: record["scope"]["environment"] == "test",
        closure_sha256="f" * 64,
    )
    assert inputs.row_locks(changed, **_row()) != locks  # noqa: S101


def test_a_conda_row_key_holds_its_runtime_lock_so_a_changed_runtime_rebuilds_it():
    # release-scripts locks each output's runtime at the train's Python (release build 50551556226: cudf's host
    # installs the train's pylibcudf, whose nvtx the escrow held only for Python 3.14).
    receipt = locks_receipt()
    receipt["conda"] += [
        _conda_lock("kvikio", "linux-64", "12", "run", "e"),
        _conda_lock("kvikio", "linux-64", "12", "test", "e"),
    ]

    locks = inputs.row_locks(receipt, **_row())

    assert [record["scope"]["environment"] for record in locks["conda"]] == [  # noqa: S101
        "build",
        "host",
        "run",
        "test",
    ]
    changed = _replace(
        json.loads(json.dumps(receipt)),
        "conda",
        lambda record: record["scope"]["environment"] == "run",
        closure_sha256="f" * 64,
    )
    assert inputs.row_locks(changed, **_row()) != locks  # noqa: S101


@pytest.mark.parametrize(
    "environments",
    [
        ["build"],
        ["build", "host", "test", "test"],
        ["build", "host", "run", "run"],
        ["build", "host", "lint"],
        ["host", "test"],
        ["host", "run"],
    ],
)
def test_a_conda_row_refuses_any_other_set_of_conda_locks(environments):
    receipt = locks_receipt(
        conda=[_conda_lock("kvikio", "linux-64", "12", environment, "c") for environment in environments]
    )

    with pytest.raises(ValueError, match=r"one build and one host Conda lock, and at most one run and one test lock"):
        inputs.row_locks(receipt, **_row())


def test_a_wheel_row_holds_only_its_wheel_lock():
    locks = inputs.row_locks(locks_receipt(), **_row("wheel", arch="arm64", cuda_version="13.4.3"))

    assert locks["bootstrap_conda"] == []  # noqa: S101
    assert locks["conda"] == []  # noqa: S101
    assert [record["scope"] for record in locks["wheel"]] == [  # noqa: S101
        {"platform": "aarch64-manylinux_2_28", "cuda": "13", "python": "3.12"}
    ]


def test_a_maven_row_holds_the_bootstrap_tools_and_its_wheel_lock_when_it_has_a_python():
    with_python = inputs.row_locks(locks_receipt(), **_row("maven"))
    without_python = inputs.row_locks(locks_receipt(), **_row("maven", python_version=""))

    assert len(with_python["bootstrap_conda"]) == 2 and len(with_python["wheel"]) == 1  # noqa: S101
    assert with_python["conda"] == []  # noqa: S101
    assert without_python["wheel"] == []  # noqa: S101


@pytest.mark.parametrize(
    "change",
    [
        # Another repository relocked.
        lambda receipt: _replace(
            receipt, "conda", lambda record: record["scope"]["repository"] == "cudf", sha256="e" * 64
        ),
        # The same repository on another architecture or CUDA major.
        lambda receipt: _replace(
            receipt, "conda", lambda record: record["scope"]["platform"] == "linux-aarch64", sha256="e" * 64
        ),
        lambda receipt: _replace(receipt, "conda", lambda record: record["scope"]["cuda"] == "13", sha256="e" * 64),
        # A wheel lock a conda row never reads (pyparsing 3.3.3 to 3.3.4 in run 49716246251).
        lambda receipt: _replace(receipt, "wheel", lambda record: True, sha256="e" * 64),
        # Fields of the receipt no build reads.
        lambda receipt: {**receipt, "sha256": "f" * 64, "release_blockers": [{"package": "ucx"}]},
    ],
)
def test_a_change_to_locks_the_row_does_not_read_leaves_its_locks_unchanged(change):
    assert inputs.row_locks(change(locks_receipt()), **_row()) == inputs.row_locks(locks_receipt(), **_row())  # noqa: S101


@pytest.mark.parametrize(
    ("family", "change"),
    [
        ("conda", lambda receipt: _replace(receipt, "bootstrap_conda", lambda record: True, sha256="e" * 64)),
        (
            "conda",
            lambda receipt: _replace(
                receipt,
                "conda",
                lambda record: (
                    record["scope"]
                    == {"repository": "kvikio", "platform": "linux-64", "cuda": "12", "environment": "host"}
                ),
                closure_sha256="e" * 64,
            ),
        ),
        (
            "wheel",
            lambda receipt: _replace(
                receipt,
                "wheel",
                lambda record: record["scope"] == {"platform": "x86_64-manylinux_2_28", "cuda": "12", "python": "3.12"},
                sha256="e" * 64,
            ),
        ),
        (
            "maven",
            lambda receipt: _replace(
                receipt, "bootstrap_conda", lambda record: True, path="bootstrap-channel/noarch/x.conda"
            ),
        ),
    ],
)
def test_a_change_to_a_lock_the_row_reads_changes_its_locks(family, change):
    changed = inputs.row_locks(change(locks_receipt()), **_row(family))
    assert changed != inputs.row_locks(locks_receipt(), **_row(family))  # noqa: S101


def test_a_docs_row_holds_only_the_bootstrap_tools():
    locks = inputs.row_locks(locks_receipt(), **_row("docs"), reads=("bootstrap_conda",))

    assert len(locks["bootstrap_conda"]) == 2  # noqa: S101
    assert locks["conda"] == [] and locks["wheel"] == []  # noqa: S101


def test_record_order_in_the_receipt_does_not_change_the_locks():
    reordered = locks_receipt()
    for section in ("bootstrap_conda", "conda", "wheel"):
        reordered[section].reverse()

    assert inputs.row_locks(reordered, **_row()) == inputs.row_locks(locks_receipt(), **_row())  # noqa: S101


@pytest.mark.parametrize(
    ("reads", "row"),
    [
        # Setup says what the row actually read; a read its family's locks don't cover must fail, never be unkeyed.
        (("conda",), _row("wheel")),
        (("bootstrap_conda",), _row("wheel")),
        (("conda",), _row("maven")),
        (("wheel",), _row("conda")),
        (("wheel",), _row("maven", python_version="")),
    ],
)
def test_a_read_the_rows_locks_do_not_cover_fails(reads, row):
    with pytest.raises(ValueError, match="reads"):
        inputs.row_locks(locks_receipt(), **row, reads=reads)


@pytest.mark.parametrize(
    ("receipt", "row", "message"),
    [
        (locks_receipt(), _row("container"), "family"),
        (locks_receipt(), _row("python"), "family"),
        (locks_receipt(), _row(arch="ppc64le"), "architecture"),
        # A conda row whose repository has no locks for its scope, or two of one environment.
        (locks_receipt(), _row(repository="rapidsai/cuml"), "one build and one host"),
        (
            locks_receipt(conda=[*locks_receipt()["conda"], _conda_lock("kvikio", "linux-64", "12", "host", "9")]),
            _row(),
            "one build and one host",
        ),
        (locks_receipt(wheel=[]), _row("wheel"), "exactly one"),
        (locks_receipt(bootstrap_conda=[]), _row(), "bootstrap"),
        (locks_receipt(conda="nope"), _row(), "list"),
        (locks_receipt(wheel=[{"scope": {}, "path": "p", "sha256": "x"}]), _row("wheel"), "sha256"),
    ],
)
def test_locks_the_row_cannot_be_keyed_from_exactly_fail(receipt, row, message):
    with pytest.raises(ValueError, match=message):
        inputs.row_locks(receipt, **row)


def test_cli_prints_a_rows_locks(tmp_path):
    receipt = tmp_path / "locks-receipt.json"
    receipt.write_text(json.dumps(locks_receipt()))
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(_SCRIPT),
            "row-locks",
            "--locks",
            str(receipt),
            "--repository",
            "rapidsai/kvikio",
            "--family",
            "conda",
            "--arch",
            "amd64",
            "--cuda-version",
            "12.9.2",
            "--python-version",
            "3.12",
            "--reads",
            "bootstrap_conda",
            "--reads",
            "conda",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr  # noqa: S101
    assert json.loads(result.stdout) == inputs.row_locks(locks_receipt(), **_row())  # noqa: S101


def test_cli_refuses_a_read_the_rows_locks_do_not_cover(tmp_path):
    receipt = tmp_path / "locks-receipt.json"
    receipt.write_text(json.dumps(locks_receipt()))
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(_SCRIPT),
            "row-locks",
            "--locks",
            str(receipt),
            "--repository",
            "rapidsai/kvikio",
            "--family",
            "wheel",
            "--arch",
            "amd64",
            "--cuda-version",
            "12.9.2",
            "--python-version",
            "3.12",
            "--reads",
            "conda",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0  # noqa: S101
    assert "reads" in result.stderr  # noqa: S101
    assert result.stdout == ""  # noqa: S101


# A runner-built rapidsai/docker row's image locks: per architecture, CUDA version and Python, the miniforge, base and
# notebooks conda environments and the registry and apt inputs (release-scripts image_lock_plan, lock schema 7).
IMAGE_TARGETS = ("miniforge", "base", "notebooks", "inputs")


def _image_lock(arch, cuda, python, target, sha):
    platform = {"amd64": "linux-64", "arm64": "linux-aarch64"}[arch]
    name = "inputs.json" if target == "inputs" else f"{target}-explicit.txt"
    return {
        "scope": {"arch": arch, "cuda": cuda, "platform": platform, "python": python, "target": target},
        "path": f"locks/image/{platform}/cuda-{cuda}/py{python}/{name}",
        "sha256": sha * 64,
        "closure_path": f"locks/image/{platform}/cuda-{cuda}/py{python}/{target}-closure.json",
        "closure_sha256": sha * 64,
    }


def image_locks_receipt(**changes):
    image = [
        _image_lock(arch, cuda, "3.14", target, "e")
        for arch in ("amd64", "arm64")
        for cuda in ("12.9.1", "13.4.3")
        for target in IMAGE_TARGETS
    ]
    return locks_receipt(**{"schema_version": 7, "image": image, **changes})


DOCKER_ROW = {"arch": "arm64", "cuda_version": "13.4.3", "python_version": "3.14"}


def test_a_docker_row_holds_exactly_its_four_image_locks():
    locks = inputs.image_locks(image_locks_receipt(), **DOCKER_ROW)

    assert set(locks) == {"schema_version", "image"}  # noqa: S101
    assert sorted(record["scope"]["target"] for record in locks["image"]) == sorted(IMAGE_TARGETS)  # noqa: S101
    assert {(r["scope"]["arch"], r["scope"]["cuda"], r["scope"]["python"]) for r in locks["image"]} == {  # noqa: S101
        ("arm64", "13.4.3", "3.14")
    }


def test_a_docker_rows_image_locks_ignore_every_other_lock_and_the_receipts_bookkeeping():
    """Run 51140599647 rebuilt all four docker rows when only the lock index's solve-cache record had changed."""
    other = image_locks_receipt()
    _replace(other, "image", lambda record: record["scope"]["arch"] == "amd64", sha256="9" * 64)
    _replace(other, "conda", lambda _record: True, sha256="9" * 64)
    other.update(sha256="1" * 64, solve_cache={"solved": 4})

    assert inputs.image_locks(other, **DOCKER_ROW) == inputs.image_locks(image_locks_receipt(), **DOCKER_ROW)  # noqa: S101


@pytest.mark.parametrize("field", ["sha256", "closure_sha256"])
def test_a_changed_image_lock_of_the_row_changes_its_locks(field):
    changed = _replace(
        image_locks_receipt(),
        "image",
        lambda record: record["scope"] == {**record["scope"], "arch": "arm64", "cuda": "13.4.3", "target": "base"},
        **{field: "9" * 64},
    )

    assert inputs.image_locks(changed, **DOCKER_ROW) != inputs.image_locks(image_locks_receipt(), **DOCKER_ROW)  # noqa: S101


def test_record_order_does_not_change_a_docker_rows_image_locks():
    reordered = image_locks_receipt()
    reordered["image"].reverse()

    assert inputs.image_locks(reordered, **DOCKER_ROW) == inputs.image_locks(image_locks_receipt(), **DOCKER_ROW)  # noqa: S101


@pytest.mark.parametrize(
    ("receipt", "row", "message"),
    [
        # A train planned before image locks, or one missing a target, cannot key the image exactly.
        (locks_receipt(), DOCKER_ROW, "image"),
        (image_locks_receipt(image="nope"), DOCKER_ROW, "list"),
        (
            image_locks_receipt(image=[r for r in image_locks_receipt()["image"] if r["scope"]["target"] != "inputs"]),
            DOCKER_ROW,
            "one image lock",
        ),
        (
            image_locks_receipt(
                image=[*image_locks_receipt()["image"], _image_lock("arm64", "13.4.3", "3.14", "base", "9")]
            ),
            DOCKER_ROW,
            "one image lock",
        ),
        (image_locks_receipt(), {**DOCKER_ROW, "python_version": "3.13"}, "one image lock"),
        (image_locks_receipt(), {**DOCKER_ROW, "cuda_version": "13"}, "one image lock"),
        (image_locks_receipt(), {**DOCKER_ROW, "arch": "ppc64le"}, "architecture"),
        (image_locks_receipt(), {**DOCKER_ROW, "python_version": ""}, "Python"),
        (
            image_locks_receipt(image=[{**image_locks_receipt()["image"][0], "sha256": "x"}]),
            DOCKER_ROW,
            "sha256",
        ),
    ],
)
def test_image_locks_the_row_cannot_be_keyed_from_exactly_fail(receipt, row, message):
    with pytest.raises(ValueError, match=message):
        inputs.image_locks(receipt, **row)


def test_cli_prints_a_docker_rows_image_locks(tmp_path):
    receipt = tmp_path / "locks-receipt.json"
    receipt.write_text(json.dumps(image_locks_receipt()))
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(_SCRIPT),
            "image-locks",
            "--locks",
            str(receipt),
            "--arch",
            "arm64",
            "--cuda-version",
            "13.4.3",
            "--python-version",
            "3.14",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr  # noqa: S101
    assert json.loads(result.stdout) == inputs.image_locks(image_locks_receipt(), **DOCKER_ROW)  # noqa: S101
