# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""A build row's reuse key: every input that decides its output, and nothing tied to one run."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "release-candidate-dependencies" / "row_reuse_key.py"
IMAGE = "ghcr.io/rapidsai/release-candidates/ci-conda@sha256:" + "a" * 64
REVISIONS = {"gha-tools": "1" * 40, "shared-actions": "2" * 40, "shared-workflows": "3" * 40}
# What the generator passes as candidate-row-identity: the release file's static with: values for the job. Run- and
# train-bound values (date, build-datetime, branch, the train digest, the image map) are expressions and never in it.
ROW_IDENTITY = {
    "script": "ci/build_cpp.sh",
    "repo": "rapidsai/kvikio",
    "node_type": "cpu8",
    "matrix_type": "nightly",
    "candidate-producer-repository-id": "453147629",
    "candidate-role": "release-build",
    "candidate-python-versions": "3.12",
    "upload-artifacts": True,
}


def build_inputs(**changes):
    value = {
        "schema_version": 1,
        "train_inputs": {"lock_receipt_sha256": "4" * 64, "variant_receipt_sha256": "5" * 64},
        "build_policy": {"sccache": True},
        "build_implementation_repositories": {"shared-actions": "rapidsai/shared-actions"},
        "source_inputs": {"kvikio": "6" * 40},
    }
    value.update(changes)
    return value


def upstream(*dependencies):
    return {"schema_version": 1, "dependencies": list(dependencies)}


def dependency(sha="7", digest="8"):
    return {
        "artifact_key": "artifacts/rapids-logger/" + digest * 64,
        "path": "linux-64/rapids-logger-0.1-h0_0.conda",
        "release_catalog_key": "conda:rapids-logger",
        "producer": {"repository": "rapidsai/rapids-logger", "sha": sha * 40, "build_input_digest": digest * 64},
        "sha256": "9" * 64,
        "package": {"name": "rapids-logger"},
    }


def row_locks(sha="c"):
    """row_key_inputs.py's row-locks document for a Conda row: the bootstrap tools and its build and host locks."""
    return {
        "schema_version": 1,
        "bootstrap_conda": [
            {"package": "rapids-build-backend", "path": "bootstrap-channel/noarch/b.conda", "sha256": "a" * 64}
        ],
        "conda": [
            {
                "scope": {"repository": "kvikio", "platform": "linux-64", "cuda": "12", "environment": environment},
                "path": f"locks/{environment}-constraints.txt",
                "sha256": sha * 64,
            }
            for environment in ("build", "host")
        ],
        "wheel": [],
    }


def compute(tmp_path, *, inputs=None, deps=None, locks=None, **overrides):
    (tmp_path / "build-inputs.json").write_text(json.dumps(inputs or build_inputs()))
    (tmp_path / "upstream-inputs.json").write_text(json.dumps(deps or upstream(dependency())))
    (tmp_path / "row-locks.json").write_text(json.dumps(locks or row_locks()))
    arguments = {
        "producer-repository": "rapidsai/kvikio",
        "producer-sha": "a" * 40,
        "unit": "conda:kvikio",
        "family": "conda",
        "arch": "amd64",
        "cuda-version": "12.9.2",
        "python-version": "3.12",
        "implementation-revisions": json.dumps(REVISIONS),
        "runtime-image": IMAGE,
        "build-inputs": str(tmp_path / "build-inputs.json"),
        "upstream-inputs": str(tmp_path / "upstream-inputs.json"),
        "row-locks": str(tmp_path / "row-locks.json"),
        "output": str(tmp_path / "row-reuse-key.json"),
        "row-entrypoint": "conda-cpp-build-release",
        "row-identity": json.dumps(ROW_IDENTITY),
    }
    arguments.update(overrides)
    command = [sys.executable, str(SCRIPT)]
    for name, value in arguments.items():
        if value is not None:
            command += [f"--{name}", value]
    result = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    return result, tmp_path / "row-reuse-key.json"


def test_the_key_is_the_sha256_of_the_canonical_record_it_writes(tmp_path):
    result, output = compute(tmp_path)
    assert result.returncode == 0, result.stderr  # noqa: S101
    record = output.read_bytes()
    assert result.stdout.strip() == hashlib.sha256(record).hexdigest()  # noqa: S101
    document = json.loads(record)
    assert document["runtime_image"] == IMAGE  # noqa: S101
    assert document["producer"] == {"repository": "rapidsai/kvikio", "sha": "a" * 40}  # noqa: S101
    assert document["row"] == {  # noqa: S101
        "unit": "conda:kvikio",
        "family": "conda",
        "arch": "amd64",
        "cuda_version": "12.9.2",
        "python_version": "3.12",
    }
    assert document["implementation_revisions"] == REVISIONS  # noqa: S101
    assert document["build"] == {  # noqa: S101
        "entrypoint": "conda-cpp-build-release",
        "identity": ROW_IDENTITY,
    }
    assert record == json.dumps(document, sort_keys=True, separators=(",", ":")).encode()  # noqa: S101


def key(tmp_path, name, **overrides):
    directory = tmp_path / name
    directory.mkdir()
    result, _ = compute(directory, **overrides)
    assert result.returncode == 0, result.stderr  # noqa: S101
    return result.stdout.strip()


@pytest.mark.parametrize(
    "change",
    [
        {"producer-sha": "b" * 40},
        {"arch": "arm64"},
        {"cuda-version": "13.4.3"},
        {"python-version": "3.13"},
        {"unit": "wheel:kvikio"},
        {"runtime-image": "ghcr.io/rapidsai/release-candidates/ci-conda@sha256:" + "b" * 64},
        {"implementation-revisions": json.dumps({**REVISIONS, "shared-actions": "f" * 40})},
        {"inputs": build_inputs(build_policy={"sccache": False})},
        # A rebuilt upstream row has a new digest, so every row that consumed it must rebuild too.
        {"deps": upstream(dependency(digest="c"))},
        {"deps": upstream(dependency(), dependency(sha="d", digest="e"))},
        # A repository's C++ and Python builds share unit, family, arch, CUDA and Python; only the build they run
        # tells them apart (release run 45540771695 gave both the same key).
        {"row-entrypoint": "conda-python-build-release"},
        {"row-identity": json.dumps({**ROW_IDENTITY, "script": "ci/build_python.sh"})},
        {"row-identity": json.dumps({**ROW_IDENTITY, "package-type": "python"})},
        {"row-identity": json.dumps({**ROW_IDENTITY, "upload-artifacts": False})},
        # The identity is used exactly as given: nothing in it is silently dropped.
        {"row-identity": json.dumps({**ROW_IDENTITY, "date": "2026-11-25"})},
    ],
)
def test_every_input_that_decides_the_output_changes_the_key(tmp_path, change):
    assert key(tmp_path, "base") != key(tmp_path, "changed", **change)  # noqa: S101


# Release run 49716246251: a relock that changed only locks this row never reads (another repository's closures, the
# wheel locks) changed the train's locks receipt, and with it every row's key.
def test_the_key_holds_the_rows_own_locks_not_the_trains_locks_receipt(tmp_path):
    result, output = compute(tmp_path)
    assert result.returncode == 0, result.stderr  # noqa: S101
    document = json.loads(output.read_bytes())

    assert document["row_locks"] == row_locks()  # noqa: S101
    assert document["build_inputs"]["train_inputs"] == {"variant_receipt_sha256": "5" * 64}  # noqa: S101


def test_a_new_locks_receipt_with_the_same_row_locks_keeps_the_key(tmp_path):
    relocked = build_inputs(train_inputs={"lock_receipt_sha256": "e" * 64, "variant_receipt_sha256": "5" * 64})

    assert key(tmp_path, "base") == key(tmp_path, "relocked", inputs=relocked)  # noqa: S101


@pytest.mark.parametrize(
    "locks",
    [
        row_locks(sha="e"),
        {**row_locks(), "bootstrap_conda": [{**row_locks()["bootstrap_conda"][0], "sha256": "e" * 64}]},
        {**row_locks(), "wheel": [{"scope": {}, "path": "w", "sha256": "e" * 64}]},
    ],
)
def test_a_change_to_the_rows_own_locks_changes_the_key(tmp_path, locks):
    assert key(tmp_path, "base") != key(tmp_path, "changed", locks=locks)  # noqa: S101


@pytest.mark.parametrize("value", [None, "missing", "not json", "[]", '{"schema_version": 2}'])
def test_a_package_row_without_valid_row_locks_fails(tmp_path, value):
    overrides = {"row-locks": None} if value is None else {"row-locks": str(tmp_path / value.replace(" ", "-"))}
    if value not in (None, "missing"):
        (tmp_path / value.replace(" ", "-")).write_text(value)
    result, output = compute(tmp_path, **overrides)

    assert result.returncode != 0  # noqa: S101
    assert "row locks" in result.stderr  # noqa: S101
    assert not output.exists()  # noqa: S101


def test_a_package_row_that_names_no_build_needs_no_row_locks(tmp_path):
    # Candidate test jobs run setup without a release entrypoint; they get no key, so they read no row locks.
    result, output = compute(tmp_path, **{"row-entrypoint": None, "row-identity": None, "row-locks": None})

    assert result.returncode == 0, result.stderr  # noqa: S101
    assert result.stdout == ""  # noqa: S101
    assert not output.exists()  # noqa: S101


def test_candidate_setup_passes_the_rows_locks_from_what_it_read():
    setup = (Path(__file__).parents[1] / "release-candidate-dependencies" / "setup.sh").read_text()
    locks = setup.index('row_key_inputs.py" row-locks')
    assert setup.index('wheel_constraint="$(bash') < locks < setup.index('row_reuse_key.py" \\')  # noqa: S101
    assert '--locks "${lock_source}"' in setup[locks:]  # noqa: S101
    assert '${row_locks_file:+--row-locks "${row_locks_file}"}' in setup  # noqa: S101
    for read in ("--reads bootstrap_conda", "--reads conda", "--reads wheel"):
        assert read in setup[:locks]  # noqa: S101


def test_identity_key_order_does_not_change_the_key(tmp_path):
    reordered = dict(reversed(list(ROW_IDENTITY.items())))
    assert key(tmp_path, "base") == key(tmp_path, "reordered", **{"row-identity": json.dumps(reordered)})  # noqa: S101


def test_no_input_exclusion_list_remains():
    # toJSON(inputs) needed one, and it leaked build-datetime (release run 45664183656) and the dispatch train digest
    # (release run 45690532489). The generator's static identity needs none.
    assert "EXCLUDED_INPUTS" not in SCRIPT.read_text()  # noqa: S101
    assert "--row-inputs" not in SCRIPT.read_text()  # noqa: S101


def test_dependency_order_does_not_change_the_key(tmp_path):
    first, second = dependency(), dependency(sha="d", digest="e")
    assert key(tmp_path, "a", deps=upstream(first, second)) == key(tmp_path, "b", deps=upstream(second, first))  # noqa: S101


@pytest.mark.parametrize(
    "overrides",
    [
        {"runtime-image": None},
        {"runtime-image": ""},
        {"runtime-image": "rapidsai/ci-conda:26.12-cuda12.9.2-rockylinux8-py3.12"},
        {"runtime-image": "ghcr.io/rapidsai/release-candidates/ci-conda:latest"},
        # Without its build identity, two builds of one repository could share a key.
        {"row-entrypoint": None, "row-identity": None},
        {"row-entrypoint": "", "row-identity": ""},
    ],
)
def test_a_row_without_a_digest_pinned_image_gets_no_key(tmp_path, overrides):
    # Without its exact environment a row cannot be matched safely: it is never indexed or reused.
    result, output = compute(tmp_path, **overrides)
    assert result.returncode == 0, result.stderr  # noqa: S101
    assert result.stdout == ""  # noqa: S101
    assert not output.exists()  # noqa: S101
    assert "no reuse key" in result.stderr  # noqa: S101


@pytest.mark.parametrize(
    "overrides",
    [
        {"producer-sha": "abc"},
        {"implementation-revisions": "{}"},
        {"implementation-revisions": "not json"},
        {"inputs": {"schema_version": 2}},
        {"deps": {"schema_version": 1, "dependencies": "x"}},
        {"row-identity": "not json"},
        {"row-identity": "[]"},
        {"row-identity": "{}"},
        # with: values are scalars; anything nested isn't a static with: value.
        {"row-identity": json.dumps({**ROW_IDENTITY, "matrix": {"include": []}})},
        {"row-identity": json.dumps({**ROW_IDENTITY, "paths": ["a"]})},
        {"row-identity": json.dumps({**ROW_IDENTITY, "nothing": None})},
        {"row-entrypoint": "../conda-cpp-build-release"},
        # Half an identity is a caller bug, not a row to build without a key.
        {"row-entrypoint": "conda-cpp-build-release", "row-identity": ""},
        {"row-entrypoint": "", "row-identity": json.dumps(ROW_IDENTITY)},
    ],
)
def test_malformed_inputs_fail(tmp_path, overrides):
    result, output = compute(tmp_path, **overrides)
    assert result.returncode != 0  # noqa: S101
    assert not output.exists()  # noqa: S101


def test_candidate_setup_computes_and_exports_the_key_after_upstream_inputs():
    setup = (Path(__file__).parents[1] / "release-candidate-dependencies" / "setup.sh").read_text()
    computed = setup.index('python3 "${script_directory}/row_reuse_key.py"')
    assert setup.index('row_key_inputs.py" upstream --selected "${selected}" >"${upstream_inputs}"') < computed  # noqa: S101
    assert setup.index('row_key_inputs.py" build-inputs') < computed  # noqa: S101
    assert '--runtime-image "${RELEASE_CANDIDATE_RUNTIME_IMAGE:-}"' in setup  # noqa: S101
    assert "printf 'RELEASE_CANDIDATE_ROW_REUSE_KEY=%s\\n'" in setup  # noqa: S101
    assert '--row-entrypoint "${RELEASE_CANDIDATE_ROW_ENTRYPOINT:-}"' in setup  # noqa: S101
    assert '--row-identity "${RELEASE_CANDIDATE_ROW_IDENTITY:-}"' in setup  # noqa: S101
    action = (Path(__file__).parents[1] / "release-candidate-dependencies" / "action.yml").read_text()
    assert "RELEASE_CANDIDATE_ROW_ENTRYPOINT: ${{ inputs.row-entrypoint }}" in action  # noqa: S101
    assert "RELEASE_CANDIDATE_ROW_IDENTITY: ${{ inputs.row-identity }}" in action  # noqa: S101
    assert "row-inputs" not in action  # noqa: S101


def development_inputs():
    return build_inputs(build_policy={"sccache": True, "tooling_in_reuse_keys": False})


def test_a_development_key_leaves_the_tooling_commits_out(tmp_path):
    result, output = compute(tmp_path, inputs=development_inputs())
    assert result.returncode == 0, result.stderr  # noqa: S101
    assert json.loads(output.read_bytes())["implementation_revisions"] == "excluded for development"  # noqa: S101
    changed_tooling = json.dumps({**REVISIONS, "shared-actions": "f" * 40})
    base = key(tmp_path, "development", inputs=development_inputs())
    new_tooling = key(
        tmp_path, "new-tooling", inputs=development_inputs(), **{"implementation-revisions": changed_tooling}
    )
    assert base == new_tooling  # noqa: S101
    # And a development key is never a normal train's key.
    assert base != key(tmp_path, "normal")  # noqa: S101


# A candidate CI image row (plans/per-row-reuse.md, 4a): keyed from its matrix row and base images by digest.
IMAGE_ROW = {
    "ARCH": "amd64",
    "CUDA_VER": "13.4.3",
    "PYTHON_VER": "3.12",
    "LINUX_VER": "rockylinux8",
    "IMAGE_REPO": "ci-conda",
    "IMAGE_NAME": "rapidsai/ci-conda:26.12-cuda13.4.3-rockylinux8-py3.12",
    "DOCKERFILE": "ci-conda.Dockerfile",
    "DOCKER_TARGET": "",
}
CUDA_BASE = "docker.io/nvidia/cuda:13.4.3-base-rockylinux8@sha256:" + "e" * 64
MINIFORGE_BASE = "docker.io/condaforge/miniforge3:26.9.4-0@sha256:" + "f" * 64


def image_inputs(**changes):
    value = {
        "schema_version": 1,
        "base_images": {"CUDA_BASE_IMAGE": CUDA_BASE, "MINIFORGE_BASE_IMAGE": MINIFORGE_BASE},
        "refresh_key": "",
        "build_policy": {"sccache": True},
        "build_implementation_repositories": {"shared-actions": "rapidsai/shared-actions"},
    }
    value.update(changes)
    return value


def image_compute(tmp_path, *, inputs=None, row=None, **overrides):
    arguments = {
        "producer-repository": "rapidsai/ci-imgs",
        "unit": "container:ci-images",
        "family": "container",
        "arch": "amd64",
        "cuda-version": "13.4.3",
        "python-version": "3.12",
        "runtime-image": None,
        "row-entrypoint": "ci-images-build-release",
        "row-identity": json.dumps({"rapids-version": "26.12"}),
        "image-row": json.dumps(row or IMAGE_ROW),
        "row-locks": None,
        **overrides,
    }
    return compute(tmp_path, inputs=inputs or image_inputs(), deps=upstream(), **arguments)


def image_key(tmp_path, name, **overrides):
    directory = tmp_path / name
    directory.mkdir()
    result, _ = image_compute(directory, **overrides)
    assert result.returncode == 0, result.stderr  # noqa: S101
    return result.stdout.strip()


def test_an_image_row_is_keyed_by_its_row_and_its_base_images(tmp_path):
    result, output = image_compute(tmp_path)
    assert result.returncode == 0, result.stderr  # noqa: S101
    record = json.loads(output.read_bytes())
    assert result.stdout.strip() == hashlib.sha256(output.read_bytes()).hexdigest()  # noqa: S101
    # row.image tells ci-conda and ci-wheel apart in the upload's per-row history.
    assert record["row"]["image"] == "ci-conda:26.12-cuda13.4.3-rockylinux8-py3.12-amd64"  # noqa: S101
    assert record["image_row"] == IMAGE_ROW  # noqa: S101
    assert record["build_inputs"]["base_images"]["CUDA_BASE_IMAGE"] == CUDA_BASE  # noqa: S101
    assert record["upstream"] == []  # noqa: S101
    assert "runtime_image" not in record  # noqa: S101


@pytest.mark.parametrize(
    "change",
    [
        {"inputs": image_inputs(base_images={"CUDA_BASE_IMAGE": CUDA_BASE.replace("e" * 64, "d" * 64)})},
        {"inputs": image_inputs(refresh_key="2026-11-25")},
        {"row": {**IMAGE_ROW, "DOCKER_TARGET": "base"}},
        {"producer-sha": "b" * 40},
        {"implementation-revisions": json.dumps({**REVISIONS, "shared-actions": "f" * 40})},
    ],
)
def test_every_input_of_an_image_changes_its_key(tmp_path, change):
    assert image_key(tmp_path, "base") != image_key(tmp_path, "changed", **change)  # noqa: S101


@pytest.mark.parametrize(
    "inputs",
    [
        image_inputs(base_images={}),
        image_inputs(base_images={"CUDA_BASE_IMAGE": "docker.io/nvidia/cuda:13.4.3-base-rockylinux8"}),
    ],
)
def test_an_image_without_digest_pinned_bases_gets_no_key(tmp_path, inputs):
    result, output = image_compute(tmp_path, inputs=inputs)
    assert result.returncode == 0, result.stderr  # noqa: S101
    assert result.stdout == ""  # noqa: S101
    assert not output.exists()  # noqa: S101
    assert "not all pinned by digest" in result.stderr  # noqa: S101


@pytest.mark.parametrize(
    "overrides",
    [
        {"runtime-image": IMAGE},
        {"family": "conda", "unit": "conda:ci-images"},
        {"arch": "arm64"},
        {"row": {**IMAGE_ROW, "IMAGE_NAME": "rapidsai/ci-wheel:26.12"}},
        {"row": {**IMAGE_ROW, "IMAGE_REPO": "citestwheel", "IMAGE_NAME": "rapidsai/citestwheel:26.12"}},
        {"row": {key: value for key, value in IMAGE_ROW.items() if key != "IMAGE_NAME"}},
        {"row": {**IMAGE_ROW, "nested": {"x": 1}}},
        {"image-row": "not json"},
    ],
)
def test_a_malformed_image_row_fails(tmp_path, overrides):
    result, output = image_compute(tmp_path, **overrides)
    assert result.returncode != 0  # noqa: S101
    assert not output.exists()  # noqa: S101


def test_an_image_row_with_upstream_packages_fails(tmp_path):
    arguments = {
        "family": "container",
        "unit": "container:ci-images",
        "cuda-version": "13.4.3",
        "runtime-image": None,
        "image-row": json.dumps(IMAGE_ROW),
        "row-locks": None,
    }
    result, output = compute(tmp_path, inputs=image_inputs(), deps=upstream(dependency()), **arguments)
    assert result.returncode != 0  # noqa: S101
    assert "consumes no upstream packages" in result.stderr  # noqa: S101
    assert not output.exists()  # noqa: S101


def test_a_container_row_without_an_image_row_still_gets_no_key(tmp_path):
    # The image entrypoint called setup without an image row before 4a; that must keep working.
    result, output = compute(
        tmp_path,
        family="container",
        unit="container:ci-images",
        **{"runtime-image": None, "row-locks": None},
        deps=upstream(),
    )
    assert result.returncode == 0, result.stderr  # noqa: S101
    assert result.stdout == ""  # noqa: S101
    assert not output.exists()  # noqa: S101


@pytest.mark.parametrize("compute_row", ["image", "container"])
def test_a_ci_image_row_refuses_row_locks(tmp_path, compute_row):
    # CI image rows are keyed from their image inputs, never from per-row locks; a docker row's are its image locks.
    locks = tmp_path / "given-row-locks.json"
    locks.write_text(json.dumps(row_locks()))
    if compute_row == "image":
        result, output = image_compute(tmp_path, **{"row-locks": str(locks)})
    else:
        result, output = compute(
            tmp_path, family="container", unit="container:ci-images", **{"runtime-image": None}, deps=upstream()
        )
    assert result.returncode != 0  # noqa: S101
    assert "row locks" in result.stderr  # noqa: S101
    assert not output.exists()  # noqa: S101


def test_setup_keys_an_image_row_from_its_image_inputs():
    setup = (Path(__file__).parents[1] / "release-candidate-dependencies" / "setup.sh").read_text()
    assert 'row_key_inputs.py" image-inputs' in setup  # noqa: S101
    assert '--image-row "${image_row}"' in setup  # noqa: S101
    assert '--build-inputs "${key_build_inputs}"' in setup  # noqa: S101
    action = (Path(__file__).parents[1] / "release-candidate-dependencies" / "action.yml").read_text()
    assert "RELEASE_CANDIDATE_IMAGE_ROW: ${{ inputs.image-row }}" in action  # noqa: S101


# A rapidsai/docker image row (container:rapids-docker): built on the runner from the train's conda packages and the
# frozen integration source, so it keys on those, on the producer commit and on its own matrix row. One row builds both
# base and notebooks, so the row carries no KIND: this is the entry shared-workflows' docker release workflow sends.
DOCKER_ROW = {
    "CUDA_VER": "13.4.3",
    "PYTHON_VER": "3.14",
    "LINUX_VER": "ubuntu24.04",
    "LINUX_DISTRO": "ubuntu",
    "LINUX_DISTRO_VER": "24.04",
    "CUDA_TAG": "13",
    "ARCH": "amd64",
}
DOCKER_SOURCES = {
    "schema_version": 1,
    "sources": {
        "docker": {"repository": "rapidsai/docker", "revision": "a" * 40},
        "integration": {"repository": "rapidsai/integration", "revision": "b" * 40},
    },
    "build_tools": {
        "dependency-file-generator": {"repository": "rapidsai/dependency-file-generator", "revision": "c" * 40},
        "rapids-metadata": {"repository": "rapidsai/rapids-metadata", "revision": "d" * 40},
    },
}


def docker_inputs(sources=None, **changes):
    return build_inputs(source_inputs=sources or DOCKER_SOURCES, **changes)


def image_locks(sha="e", arch="amd64", cuda="13.4.3", python="3.14"):
    """row_key_inputs.py's image-locks document for a docker row: its four image locks."""
    platform = {"amd64": "linux-64", "arm64": "linux-aarch64"}[arch]
    return {
        "schema_version": 1,
        "image": [
            {
                "scope": {"arch": arch, "cuda": cuda, "platform": platform, "python": python, "target": target},
                "path": f"locks/image/{platform}/cuda-{cuda}/py{python}/{target}",
                "sha256": sha * 64,
            }
            for target in ("base", "inputs", "miniforge", "notebooks")
        ],
    }


def docker_compute(tmp_path, *, inputs=None, row=None, deps=None, locks=None, **overrides):
    arguments = {
        "producer-repository": "rapidsai/docker",
        "unit": "container:rapids-docker",
        "family": "container",
        "cuda-version": "13.4.3",
        "python-version": "3.14",
        "runtime-image": None,
        "row-entrypoint": "docker-images-build-release",
        "row-identity": json.dumps({"sha-pinned": "yes", "rapids-version": "26.12"}),
        "row-matrix": json.dumps(row or DOCKER_ROW),
    }
    arguments.update(overrides)
    return compute(
        tmp_path,
        inputs=inputs or docker_inputs(),
        deps=deps or upstream(dependency()),
        locks=locks or image_locks(arch=arguments.get("arch", "amd64"), cuda=arguments["cuda-version"]),
        **arguments,
    )


def docker_key(tmp_path, name, **overrides):
    directory = tmp_path / name
    directory.mkdir()
    result, _ = docker_compute(directory, **overrides)
    assert result.returncode == 0, result.stderr  # noqa: S101
    return result.stdout.strip()


def test_a_docker_row_runs_in_no_candidate_image_and_is_keyed_by_its_matrix_row_and_inputs(tmp_path):
    result, output = docker_compute(tmp_path)
    assert result.returncode == 0, result.stderr  # noqa: S101
    record = json.loads(output.read_bytes())
    assert result.stdout.strip() == hashlib.sha256(output.read_bytes()).hexdigest()  # noqa: S101
    assert record["matrix_row"] == DOCKER_ROW  # noqa: S101
    assert record["row"]["unit"] == "container:rapids-docker"  # noqa: S101
    assert record["build_inputs"]["source_inputs"] == DOCKER_SOURCES  # noqa: S101
    assert record["upstream"] == [dependency()]  # noqa: S101
    assert record["row_locks"] == image_locks()  # noqa: S101
    assert "lock_receipt_sha256" not in record["build_inputs"]["train_inputs"]  # noqa: S101
    assert "runtime_image" not in record  # noqa: S101


@pytest.mark.parametrize(
    "change",
    [
        {"row": {**DOCKER_ROW, "LINUX_DISTRO_VER": "22.04"}},
        {"row": {**DOCKER_ROW, "LINUX_VER": "ubuntu22.04"}},
        {"arch": "arm64", "row": {**DOCKER_ROW, "ARCH": "arm64"}},
        {"cuda-version": "12.9.1", "row": {**DOCKER_ROW, "CUDA_VER": "12.9.1", "CUDA_TAG": "12"}},
        {"producer-sha": "e" * 40},
        {"implementation-revisions": json.dumps({**REVISIONS, "shared-workflows": "f" * 40})},
        # A conda package the image installs was rebuilt.
        {"deps": upstream(dependency(digest="c"))},
        # The frozen integration source, or a tool the image installs, moved.
        {
            "inputs": docker_inputs(
                {
                    **DOCKER_SOURCES,
                    "sources": {
                        **DOCKER_SOURCES["sources"],
                        "integration": {"repository": "rapidsai/integration", "revision": "9" * 40},
                    },
                }
            )
        },
        {
            "inputs": docker_inputs(
                {
                    **DOCKER_SOURCES,
                    "build_tools": {
                        **DOCKER_SOURCES["build_tools"],
                        "rapids-metadata": {"repository": "rapidsai/rapids-metadata", "revision": "9" * 40},
                    },
                }
            )
        },
        {"row-entrypoint": "docker-images-build-release-v2"},
        {"row-identity": json.dumps({"sha-pinned": "yes", "rapids-version": "27.02"})},
        # One of its image locks (a conda environment, a base image or its apt inputs) was solved again differently.
        {"locks": image_locks(sha="9")},
    ],
)
def test_every_input_that_decides_a_docker_image_changes_its_key(tmp_path, change):
    assert docker_key(tmp_path, "base") != docker_key(tmp_path, "changed", **change)  # noqa: S101


def test_a_docker_row_is_keyed_the_same_when_nothing_changed(tmp_path):
    assert docker_key(tmp_path, "one") == docker_key(tmp_path, "two")  # noqa: S101


def test_a_docker_rows_key_ignores_the_trains_whole_locks_receipt(tmp_path):
    """Run 51140599647 rebuilt all four docker rows when only the lock index's solve-cache record had changed: the
    row's key held the digest of the whole receipt. It holds its own image locks instead, as package rows hold theirs.
    """
    relocked = docker_inputs(train_inputs={"lock_receipt_sha256": "e" * 64, "variant_receipt_sha256": "5" * 64})
    assert docker_key(tmp_path, "one") == docker_key(tmp_path, "two", inputs=relocked)  # noqa: S101


@pytest.mark.parametrize(
    "overrides",
    [
        # Nothing tells the rows apart without the row's matrix entry: refuse, never share a key.
        {"row-matrix": None},
        {"row-matrix": ""},
        {"row-matrix": "not json"},
        {"row-matrix": "[]"},
        {"row-matrix": json.dumps({**DOCKER_ROW, "ARCH": "arm64"})},
        {"row-matrix": json.dumps({**DOCKER_ROW, "CUDA_VER": "12.9.1"})},
        {"row-matrix": json.dumps({**DOCKER_ROW, "PYTHON_VER": "3.13"})},
        {"row-matrix": json.dumps({**DOCKER_ROW, "ARCH": ""})},
        {"row-matrix": json.dumps({**DOCKER_ROW, "ARCHES": ["amd64", "arm64"]})},
        {"row-matrix": json.dumps({k: v for k, v in DOCKER_ROW.items() if k != "ARCH"})},
        {"row-matrix": json.dumps({k: v for k, v in DOCKER_ROW.items() if k != "CUDA_VER"})},
        {"row-matrix": json.dumps({k: v for k, v in DOCKER_ROW.items() if k != "PYTHON_VER"})},
        # A docker row runs in no candidate image.
        {"runtime-image": IMAGE},
        # Only the rapids-docker unit builds on the runner; anything else would be keyed without its environment.
        {"unit": "container:ci-images"},
        {"unit": "container:other"},
        {"family": "conda"},
        # It consumes the train's conda packages and frozen sources; a train that records none is not keyed blind.
        {"deps": upstream()},
        {"inputs": docker_inputs({"schema_version": 1, "sources": {}, "build_tools": {}})},
        {"inputs": docker_inputs({**DOCKER_SOURCES, "sources": {"docker": DOCKER_SOURCES["sources"]["docker"]}})},
        {"inputs": docker_inputs({**DOCKER_SOURCES, "build_tools": {}})},
        # It is keyed on its image locks; without them, or with the wrong ones, it would be keyed blind.
        {"row-locks": None},
        {"locks": {"schema_version": 1, "image": []}},
        {"locks": {**image_locks(), "image": image_locks()["image"][:3]}},
        {"locks": row_locks()},
        {"locks": {**image_locks(), "conda": []}},
        {"locks": image_locks(arch="arm64")},
        {"locks": image_locks(cuda="12.9.1")},
        {"locks": image_locks(python="3.13")},
    ],
)
def test_a_docker_row_that_cannot_be_keyed_exactly_fails_instead_of_sharing_or_skipping_a_key(tmp_path, overrides):
    result, output = docker_compute(tmp_path, **overrides)
    assert result.returncode != 0  # noqa: S101
    assert result.stdout == ""  # noqa: S101
    assert not output.exists()  # noqa: S101


def test_a_docker_row_that_names_no_build_gets_no_key(tmp_path):
    result, output = docker_compute(tmp_path, **{"row-entrypoint": None, "row-identity": None})
    assert result.returncode == 0, result.stderr  # noqa: S101
    assert result.stdout == ""  # noqa: S101
    assert not output.exists()  # noqa: S101
    assert "no reuse key" in result.stderr  # noqa: S101


@pytest.mark.parametrize("unit", ["conda:kvikio", "container:ci-images"])
def test_a_row_matrix_is_refused_outside_a_runner_built_container_row(tmp_path, unit):
    result, _ = compute(tmp_path, **{"row-matrix": json.dumps(DOCKER_ROW), "unit": unit})
    assert result.returncode != 0  # noqa: S101


def test_candidate_setup_passes_the_row_matrix_to_the_key():
    root = Path(__file__).parents[1] / "release-candidate-dependencies"
    assert '--row-matrix "${RELEASE_CANDIDATE_ROW_MATRIX:-}"' in (root / "setup.sh").read_text()  # noqa: S101
    action = (root / "action.yml").read_text()
    assert "RELEASE_CANDIDATE_ROW_MATRIX: ${{ inputs.row-matrix }}" in action  # noqa: S101
    assert "\n  row-matrix:\n" in action  # noqa: S101


def test_candidate_setup_keys_a_docker_row_on_its_image_locks():
    setup = (Path(__file__).parents[1] / "release-candidate-dependencies" / "setup.sh").read_text()
    branch = setup[setup.index('elif [[ -n "${RELEASE_CANDIDATE_ROW_MATRIX:-}"') :]
    branch = branch[: branch.index("\nfi\n")]
    assert 'row_key_inputs.py" image-locks' in branch  # noqa: S101
    assert '--locks "${lock_source}"' in branch  # noqa: S101
    for argument in ("--arch", "--cuda-version", "--python-version"):
        assert argument in branch  # noqa: S101
    assert '>"${row_locks_file}"' in branch  # noqa: S101
