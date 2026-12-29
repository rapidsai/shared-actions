# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""A patch train binds its unpatched repositories to its base train's released artifacts, or stops the run."""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "release-candidate-dependencies"))
sys.path.insert(0, str(Path(__file__).parent))

import reuse_plan
from row_reuse import S3
from test_reuse_plan import IMAGES, KVIKIO_JOB, KVIKIO_SHA, LOCKS_BYTES, LOGGER_JOB, RUN, TRAIN, get, put, train_digest
from test_reuse_plan_decide_job import store  # noqa: F401 - a fixture whose fake aws also runs reference-binding.sh
from test_reuse_plan_images import IMAGE_JOB, image_record

BASE_RUN = "300"
DOCKER_SHA = "b" * 40
GITHUB = {**TRAIN["github_repositories"], "docker": "rapidsai/docker"}
INDEX_JOB = {"id": "ci-imgs--candidate-indexes", "repository": "rapidsai/ci-imgs", "project": "ci-imgs"}
DOCKER_JOB = {"id": "docker--candidate-images", "repository": "rapidsai/docker", "project": "docker"}
# A second job of the carried unit, which consumers of the unit wait for as well.
LOGGER_PYTHON_JOB = {
    **LOGGER_JOB,
    "id": "rapids-logger--conda-python-build",
    "needs": [LOGGER_JOB["id"]],
    "identity": {"script": "ci/build_python.sh", "repo": "rapidsai/rapids-logger"},
}
MANIFEST = {
    "schema_version": 1,
    "jobs": [KVIKIO_JOB, LOGGER_JOB, LOGGER_PYTHON_JOB, IMAGE_JOB],
    "whole_jobs": [INDEX_JOB, DOCKER_JOB],
}
CARRIED_JOBS = [IMAGE_JOB["id"], LOGGER_JOB["id"], LOGGER_PYTHON_JOB["id"], INDEX_JOB["id"], DOCKER_JOB["id"]]


def base_train():
    train = copy.deepcopy(TRAIN)
    for unit in train["release_units"]:
        unit.setdefault("repository", unit["id"].split(":")[1].removesuffix("-java"))
    train["release_units"] += [
        {"id": "container:ci-images", "artifact_family": "container", "repository": "ci-imgs", "dependencies": []},
        {"id": "container:rapids-docker", "artifact_family": "container", "repository": "docker", "dependencies": []},
    ]
    train["source_revisions"]["docker"] = DOCKER_SHA
    train["github_repositories"] = GITHUB
    return train


BASE_TRAIN = base_train()
BASE = train_digest(BASE_TRAIN)


def store_train(root, train, run):
    digest = train_digest(train)
    put(root, f"train-state/{digest}/release-train.json", json.dumps({**train, "train_sha256": digest}).encode())
    put(root, f"train-state/{digest}/inputs/locks/index.json", LOCKS_BYTES)
    runs = dict.fromkeys(train["source_revisions"], run)
    put(root, f"train-state/{digest}/scheduler-state.json", json.dumps({"workflow_runs": runs}).encode())
    return digest


def complete(root, train, run, attempt):
    record = {"schema_version": 1, "train_sha256": train, "run_id": run, "run_attempt": attempt, "result": "complete"}
    put(root, f"train-state/{train}/completions/{run}.{attempt}.json", json.dumps(record).encode())


def build(root, repository, artifact, unit, path, package, *, data=None, run=BASE_RUN, attempt="1", train=BASE):
    """One artifact as the upload of a row of ``run`` leaves it; return its reference."""
    data = data or f"{artifact} bytes".encode()
    digest = hashlib.sha256(f"{artifact}/{run}.{attempt}/".encode() + data).hexdigest()
    artifact_key = f"artifacts/{repository}/{digest}"
    sha256 = put(root, f"{artifact_key}/{path}", data)
    index = {"build_input_digest": digest, "entries": [{"path": path, "sha256": sha256}]}
    put(root, f"{artifact_key}/artifact-index.json", json.dumps(index).encode())
    directory = f"train-state/{train}/{repository}/{run}.{attempt}/{digest}"
    catalog = {
        "source": {
            "artifact": artifact,
            "run_id": run,
            "run_attempt": attempt,
            "repository": GITHUB[repository],
            "sha": BASE_TRAIN["source_revisions"][repository],
            "matrix": {"python_version": ""},
        },
        "entries": [{"release_catalog_key": unit, "path": path, "sha256": sha256, "package": package}],
    }
    put(root, f"{directory}/release-catalog-entries.{artifact}.json", json.dumps(catalog).encode())
    reference = {
        "schema_version": 4,
        "producer": "shared-workflows",
        "storage_layout": 2,
        "train_sha256": train,
        "repository": GITHUB[repository],
        "source_artifact": artifact,
        "source_run_id": run,
        "source_run_attempt": attempt,
        "build_input_digest": digest,
        "artifact_key": artifact_key,
        "build_record_key": f"{artifact_key}/build-record.json",
        "artifact_index_key": f"{artifact_key}/artifact-index.json",
        "bundle_key": f"{directory}/release-catalog-entries.{artifact}.json",
    }
    put(root, f"{directory}/bundle-reference.{artifact}.json", json.dumps(reference).encode())
    return reference


def build_logger(root, arch, **options):
    platform = {"amd64": "linux-64", "arm64": "linux-aarch64"}[arch]
    package = {"name": "rapids-logger", "version": "26.12.00", "build": "h0", "platform": platform}
    path = f"{platform}/rapids-logger-26.12.00-h0.conda"
    return build(
        root, "rapids-logger", f"rapids-logger_conda_cpp_{arch}", "conda:rapids-logger", path, package, **options
    )


def build_images(root, **options):
    for row in IMAGE_JOB["matrix"]["include"]:
        arch = row["ARCH"]
        record = image_record(row, IMAGES[f"ci-conda:13-{arch}"].split("@", 1)[1])
        package = {"name": "docker.io/rapidsai/ci-conda", "build": f"13-{arch}", "platform": f"linux/{arch}"}
        path = f"image-ci-conda-13-{arch}.oci-image.json"
        data = json.dumps(record).encode()
        build(root, "ci-imgs", f"ci-images-{arch}", "container:ci-images", path, package, data=data, **options)
    package = {"name": "docker.io/rapidsai/ci-conda", "build": "13", "platform": "linux/amd64+linux/arm64"}
    path = "index-ci-conda-13.oci-index.json"
    build(root, "ci-imgs", "ci-images-index", "container:ci-images", path, package, **options)


def build_docker(root, **options):
    package = {"name": "docker.io/rapidsai/base", "build": "26.12-cuda13", "platform": "linux/amd64"}
    build(root, "docker", "docker-base", "container:rapids-docker", "base.oci-image.json", package, **options)


def build_base(root, **options):
    for arch in ("amd64", "arm64"):
        build_logger(root, arch, **options)
    build_images(root, **options)
    build_docker(root, **options)


def approved(root, train=BASE, run=BASE_RUN):
    """What the base's readiness record lists: every file of the run's catalogs."""
    files = {}
    for path in (root / f"train-state/{train}").glob(f"*/{run}.*/*/release-catalog-entries.*.json"):
        for entry in json.loads(path.read_text())["entries"]:
            files.setdefault(entry["release_catalog_key"], {})[entry["path"]] = entry["sha256"]
    return files


def patch_train(root, carried=None, **changes):
    """Store a patch of kvikio, which moves to a new commit, and return its digest."""
    train = copy.deepcopy(BASE_TRAIN)
    train["release_patch"] = "01"
    train["source_revisions"]["kvikio"] = "d" * 40
    for unit in train["release_units"]:
        if unit.get("source_revision") == KVIKIO_SHA:
            unit["source_revision"] = "d" * 40
    train["patch"] = {
        "base_train_sha256": BASE,
        "repositories": {"kvikio": "01"},
        "carried_artifacts": approved(root) if carried is None else carried,
        **changes,
    }
    return store_train(root, train, RUN)


@pytest.fixture
def base(store):  # noqa: F811 - the imported fixture
    """A completed base run with every artifact of the three repositories the patch carries."""
    store_train(store, BASE_TRAIN, BASE_RUN)
    build_base(store)
    complete(store, BASE, BASE_RUN, "1")
    return store


def workspace(tmp_path, name="carry-work"):
    path = tmp_path / name
    path.mkdir(exist_ok=True)
    return path


def plan(tmp_path, train, manifest=MANIFEST, **options):
    return reuse_plan.plan(
        S3("candidate-store"),
        manifest,
        train_sha256=train,
        run_id=RUN,
        run_attempt="1",
        image_map={},
        workspace=workspace(tmp_path),
        **options,
    )


def written(root, train):
    """What the plan wrote into the patch train."""
    return sorted(
        path.name for path in (root / f"train-state/{train}").glob("*/**/*.json") if "inputs" not in str(path)
    )


def assert_refused(tmp_path, root, train, message, manifest=MANIFEST):
    with pytest.raises(reuse_plan.PlanError, match=message):
        plan(tmp_path, train, manifest)
    assert written(root, train) == []  # noqa: S101


def test_only_the_patched_repository_builds_and_the_rest_is_bound_to_the_base(base, tmp_path):
    train = patch_train(base)
    matrices, reused, outcomes, image_map = plan(tmp_path, train)

    assert matrices == {KVIKIO_JOB["id"]: KVIKIO_JOB["matrix"]}  # noqa: S101
    # The jobs with no rows in the plan too, or they would build what is already bound.
    assert reused == CARRIED_JOBS  # noqa: S101
    # The patched packages build in the base's own CI images.
    assert image_map == IMAGES  # noqa: S101
    carried = {outcome for job, _, outcome in outcomes if job != KVIKIO_JOB["id"]}
    assert carried == {f"reused from run {BASE_RUN}.1"}  # noqa: S101

    references = [path for path in (base / f"train-state/{train}").rglob("bundle-reference.*.json")]
    assert len(references) == 6  # noqa: S101
    for path in references:
        copied = json.loads(path.read_text())
        original = get(base, f"train-state/{BASE}/{path.relative_to(base / f'train-state/{train}')}")
        reuse = copied.pop("reuse")
        assert copied == {**original, "train_sha256": train}  # noqa: S101
        assert reuse["source_train_sha256"] == BASE  # noqa: S101
        # Every carried object is recorded by version and checksum, as a reused row's is.
        for key, item in reuse["artifact_objects"].items():
            data = (base / key).read_bytes()
            assert (item["sha256"], item["size"]) == (hashlib.sha256(data).hexdigest(), len(data))  # noqa: S101
        artifact = copied["source_artifact"]
        binding = get(base, f"train-state/{train}/{path.parts[-4]}/reuse-bindings/{RUN}/{artifact}.json")
        assert (binding["run_id"], binding["source_run_id"]) == (RUN, BASE_RUN)  # noqa: S101


def test_dependency_setup_reads_exactly_the_carried_catalogs(base, tmp_path):
    train = patch_train(base)
    plan(tmp_path, train)
    # Chosen by reference-binding.sh, as setup chooses them.
    records = reuse_plan._run_catalog_records(
        S3("candidate-store"),
        train_sha256=train,
        run_id=RUN,
        train_prefix="train-state",
        workspace=workspace(tmp_path, "setup-work"),
    )
    files = {}
    for record in records:
        for entry in record["entries"]:
            files.setdefault(entry["release_catalog_key"], {})[entry["path"]] = entry["sha256"]
    assert files == approved(base)  # noqa: S101


def test_a_patched_row_is_keyed_on_the_carried_upstream_packages(base, tmp_path, monkeypatch):
    seen = []
    row_key = reuse_plan._row_key
    monkeypatch.setattr(reuse_plan, "_row_key", lambda *args: seen.append(args[5]) or row_key(*args))
    plan(tmp_path, patch_train(base))
    assert len(seen) == 2  # noqa: S101
    for records in seen:
        # Once each, though two jobs of rapids-logger are carried with the same artifacts.
        paths = sorted(entry["path"] for record in records for entry in record["entries"])
        assert paths == [f"{arch}/rapids-logger-26.12.00-h0.conda" for arch in ("linux-64", "linux-aarch64")]  # noqa: S101


def test_planning_a_patch_train_writes_only_its_plan(base, tmp_path):
    train = patch_train(base)
    record, outcomes, reused = reuse_plan.plan_train(
        S3("candidate-store"),
        MANIFEST,
        train_sha256=train,
        planning_run_id="900",
        planning_run_attempt="1",
        workspace=workspace(tmp_path),
    )
    assert reused == CARRIED_JOBS  # noqa: S101
    assert len(record["rows"]) == len(outcomes) == 8  # noqa: S101
    assert written(base, train) == ["900-1.json"]  # noqa: S101


def test_a_recorded_plan_cannot_be_applied_to_a_patch_train(base, tmp_path):
    train = patch_train(base)
    with pytest.raises(reuse_plan.PlanError, match="does not carry a patch train's base"):
        reuse_plan.apply_plan(
            S3("candidate-store"),
            MANIFEST,
            train_sha256=train,
            run_id=RUN,
            run_attempt="1",
            workspace=workspace(tmp_path),
        )
    assert written(base, train) == []  # noqa: S101


def test_rerunning_the_plan_changes_nothing(base, tmp_path):
    train = patch_train(base)
    first = plan(tmp_path, train)
    before = written(base, train)
    assert plan(tmp_path, train) == first  # noqa: S101
    assert written(base, train) == before  # noqa: S101


# ----- which run of the base ------------------------------------------------------------------------------------------


def test_the_run_with_the_approved_files_is_taken_not_the_newest(base, tmp_path):
    files = approved(base)
    build_base(base, run="310")
    build_logger(base, "amd64", run="310", attempt="2", data=b"another build of the same version")
    complete(base, BASE, "310", "2")
    # A newer run that never completed is not even considered.
    build_base(base, run="320")
    _, _, outcomes, _ = plan(tmp_path, patch_train(base, files))
    assert {outcome for *_, outcome in outcomes if outcome.startswith("reused")} == {"reused from run 300.1"}  # noqa: S101


def test_an_artifact_built_again_in_a_later_attempt_is_taken_from_it(base, tmp_path):
    build_logger(base, "amd64", attempt="2", data=b"attempt two")
    complete(base, BASE, BASE_RUN, "2")
    files = approved(base)
    files["conda:rapids-logger"]["linux-64/rapids-logger-26.12.00-h0.conda"] = hashlib.sha256(
        b"attempt two"
    ).hexdigest()
    train = patch_train(base, files)
    plan(tmp_path, train)
    binding = get(base, f"train-state/{train}/rapids-logger/reuse-bindings/{RUN}/rapids-logger_conda_cpp_amd64.json")
    assert binding["source_run_attempt"] == "2"  # noqa: S101


def test_an_artifact_the_base_reused_keeps_the_train_that_built_it(base, tmp_path):
    # The base itself may be a patch, or have reused rows: its reference then names an even earlier train.
    earlier = "c" * 64
    original = build_logger(base, "amd64")
    digest = original["build_input_digest"]
    ((folder),) = (base / f"train-state/{BASE}/rapids-logger/{BASE_RUN}.1").glob(digest)
    head = {}
    for path in (base / original["artifact_key"]).rglob("*.conda"):
        data = path.read_bytes()
        sha256 = hashlib.sha256(data).hexdigest()
        head[path.relative_to(base).as_posix()] = {"version_id": f"v-{sha256[:8]}", "sha256": sha256, "size": len(data)}
    reused = {
        **original,
        "source_run_id": "200",
        "reuse": {"source_train_sha256": earlier, "artifact_objects": head},
    }
    name = "rapids-logger_conda_cpp_amd64"
    (folder / f"bundle-reference.{name}.json").unlink()
    root = f"train-state/{BASE}/rapids-logger"
    put(base, f"{root}/200.1/{digest}/bundle-reference.{name}.json", json.dumps(reused).encode())
    binding = {"source_run_id": "200", "source_run_attempt": "1", "build_input_digest": digest}
    put(base, f"{root}/reuse-bindings/{BASE_RUN}/{name}.json", json.dumps(binding).encode())

    train = patch_train(base)
    assert_refused(tmp_path, base, train, r"run 200\.1 has no completion record")
    complete(base, earlier, "200", "1")
    plan(tmp_path, train)
    copied = get(base, f"train-state/{train}/rapids-logger/200.1/{digest}/bundle-reference.{name}.json")
    assert copied["reuse"] == reused["reuse"]  # noqa: S101
    bound = get(base, f"train-state/{train}/rapids-logger/reuse-bindings/{RUN}/{name}.json")
    assert bound["source_run_id"] == "200"  # noqa: S101


def test_a_second_copy_of_a_file_name_is_carried_when_the_approved_one_is_there(base, tmp_path):
    # Two rows build one noarch package; collection approves one copy and still requires both rows.
    files = approved(base)
    package = {"name": "rapids-logger", "platform": "linux-64"}
    path = "linux-64/rapids-logger-26.12.00-h0.conda"
    build(base, "rapids-logger", "rapids-logger_other", "conda:rapids-logger", path, package, data=b"other copy")
    train = patch_train(base, files)
    plan(tmp_path, train)
    assert get(base, f"train-state/{train}/rapids-logger/reuse-bindings/{RUN}/rapids-logger_other.json")  # noqa: S101


# ----- refused, with nothing written ----------------------------------------------------------------------------------


def test_a_base_without_the_approved_bytes_stops_the_run(base, tmp_path):
    files = approved(base)
    files["conda:rapids-logger"]["linux-64/rapids-logger-26.12.00-h0.conda"] = "0" * 64
    assert_refused(tmp_path, base, patch_train(base, files), r"with sha256 0{64} is missing")


def test_a_base_file_nobody_approved_stops_the_run(base, tmp_path):
    files = approved(base)
    del files["conda:rapids-logger"]["linux-64/rapids-logger-26.12.00-h0.conda"]
    assert_refused(tmp_path, base, patch_train(base, files), "is not a file the base released")


def test_a_base_with_no_completed_run_stops_the_run(base, tmp_path):
    (base / f"train-state/{BASE}/completions/{BASE_RUN}.1.json").unlink()
    assert_refused(tmp_path, base, patch_train(base), "it completed no run")


def test_a_changed_object_stops_the_run(base, tmp_path):
    train = patch_train(base)
    reference = next((base / f"train-state/{BASE}/docker").rglob("bundle-reference.*.json"))
    key = json.loads(reference.read_text())["artifact_key"]
    put(base, f"{key}/base.oci-image.json", b"changed")
    assert_refused(tmp_path, base, train, "changed since they were released")


def test_an_unpatched_repository_at_another_commit_stops_the_run(base, tmp_path):
    train = get(base, f"train-state/{patch_train(base)}/release-train.json")
    del train["train_sha256"]
    train["source_revisions"]["docker"] = "f" * 40
    assert_refused(tmp_path, base, store_train(base, train, RUN), "docker is not patched, but its source_revisions")


def test_a_repository_bound_to_another_run_stops_the_run(base, tmp_path):
    train = patch_train(base)
    runs = {**dict.fromkeys(BASE_TRAIN["source_revisions"], RUN), "docker": "1"}
    put(base, f"train-state/{train}/scheduler-state.json", json.dumps({"workflow_runs": runs}).encode())
    assert_refused(tmp_path, base, train, "docker is bound to run '1', not this run")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"base_train_sha256": "x"}, "does not say what it patches"),
        ({"base_train_sha256": "f" * 64}, "release train is missing from the candidate store"),
        ({"repositories": {}}, "does not say what it patches"),
        ({"carried_artifacts": {"conda:rapids-logger": {"file": "0"}}}, "does not say what it patches"),
        ({"carried_artifacts": {"conda:rapids-logger": {"file": "0" * 64}}}, "wrong for container:ci-images"),
    ],
)
def test_a_malformed_patch_record_stops_the_run(base, tmp_path, changes, message):
    assert_refused(tmp_path, base, patch_train(base, **changes), message)


@pytest.mark.parametrize(
    ("manifest", "message"),
    [
        ({key: value for key, value in MANIFEST.items() if key != "whole_jobs"}, "names no whole_jobs"),
        ({**MANIFEST, "whole_jobs": [{**DOCKER_JOB, "id": LOGGER_JOB["id"]}]}, "invalid or repeated"),
        ({**MANIFEST, "whole_jobs": [{**DOCKER_JOB, "repository": "rapidsai/raft"}]}, "the release file builds raft"),
    ],
)
def test_a_release_file_that_cannot_skip_its_carried_builds_stops_the_run(base, tmp_path, manifest, message):
    assert_refused(tmp_path, base, patch_train(base), message, manifest)
