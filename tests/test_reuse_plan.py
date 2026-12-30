# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""The reuse plan: every package row of a release run decided before any build job starts (per-row-reuse.md, 4b)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

_DIRECTORY = Path(__file__).parents[1] / "release-candidate-dependencies"
sys.path.insert(0, str(_DIRECTORY))
sys.path.insert(0, str(Path(__file__).parent))

import reuse_plan  # noqa: E402
from fake_aws import FAKE_AWS  # noqa: E402
from row_reuse import S3  # noqa: E402

SCRIPT = _DIRECTORY / "reuse_plan.py"
RUN = "500"
EARLIER = "c" * 64
LOGGER_SHA = "1" * 40
KVIKIO_SHA = "2" * 40
IMAGES_SHA = "0" * 40
TOOLS = {"gha-tools": "3" * 40, "shared-actions": "4" * 40, "shared-workflows": "5" * 40}
IMAGES = {
    f"ci-conda:13-{arch}": "ghcr.io/rapidsai/release-candidates/ci-conda@sha256:" + digit * 64
    for arch, digit in (("amd64", "6"), ("arm64", "7"))
}


# The train's locks receipt, staged beside it as Create/Update Train stages it; each row's key holds its own records.
def _lock(repository, platform, environment, sha="c"):
    return {
        "scope": {"repository": repository, "platform": platform, "cuda": "13", "environment": environment},
        "path": f"locks/conda/{platform}/cuda-13/{repository}/{environment}-constraints.txt",
        "sha256": sha * 64,
        "closure_sha256": sha * 64,
    }


LOCKS = {
    "schema_version": 6,
    "bootstrap_conda": [
        {"package": package, "path": f"bootstrap-channel/noarch/{package}-1.0-py_0.conda", "sha256": "a" * 64}
        for package in ("rapids-build-backend", "rapids-dependency-file-generator")
    ],
    "conda": [
        _lock(repository, platform, environment)
        for repository in ("rapids-logger", "kvikio")
        for platform in ("linux-64", "linux-aarch64")
        for environment in ("build", "host")
    ],
    "wheel": [
        {
            "scope": {"platform": platform, "cuda": "13", "python": "3.12"},
            "path": f"locks/wheel/{platform}/cuda-13/python-3.12/requirements.txt",
            "sha256": "d" * 64,
        }
        for platform in ("x86_64-manylinux_2_28", "aarch64-manylinux_2_28")
    ],
}
LOCKS_BYTES = json.dumps(LOCKS).encode()

TRAIN = {
    "release_version": "26.12",
    "release_units": [
        {
            "id": "source:rapids-logger",
            "artifact_family": "source",
            "repository": "rapids-logger",
            "source_revision": LOGGER_SHA,
            "dependencies": [],
        },
        {"id": "conda:rapids-logger", "artifact_family": "conda", "dependencies": ["source:rapids-logger"]},
        {
            "id": "source:kvikio",
            "artifact_family": "source",
            "repository": "kvikio",
            "source_revision": KVIKIO_SHA,
            "dependencies": [],
        },
        {"id": "conda:kvikio", "artifact_family": "conda", "dependencies": ["source:kvikio", "conda:rapids-logger"]},
        # A Maven unit building against its repository's own conda package, like maven:cuvs-java.
        {"id": "maven:kvikio-java", "artifact_family": "maven", "dependencies": ["source:kvikio", "conda:kvikio"]},
    ],
    "source_revisions": {"rapids-logger": LOGGER_SHA, "kvikio": KVIKIO_SHA, "ci-imgs": IMAGES_SHA},
    "github_repositories": {
        "rapids-logger": "rapidsai/rapids-logger",
        "kvikio": "rapidsai/kvikio",
        "ci-imgs": "rapidsai/ci-imgs",
    },
    # The planner records each candidate image's bases by digest (plans/per-row-reuse.md, 4a).
    "candidate_image_bases": {
        f"ci-conda:13-{arch}": {
            "CUDA_BASE_IMAGE": "docker.io/nvidia/cuda:13.4.3-base-rockylinux8@sha256:" + "e" * 64,
            "MINIFORGE_BASE_IMAGE": "docker.io/condaforge/miniforge3:26.9.4-0@sha256:" + "f" * 64,
        }
        for arch in ("amd64", "arm64")
    },
    "build_tool_revisions": {
        "dependency-file-generator": "8" * 40,
        "rapids-build-backend": "9" * 40,
        "rapids-cmake": "a" * 40,
    },
    "build_implementation_revisions": TOOLS,
    "input_receipts": {
        "locks": {"path": "locks/index.json", "sha256": hashlib.sha256(LOCKS_BYTES).hexdigest()},
        "variants": {"path": "variants/collection.json", "sha256": "d" * 64},
    },
    "candidate_build_policy": {"sccache": True},
}


def rows(*arches):
    return [
        {
            "ARCH": arch,
            "PY_VER": "3.12",
            "CUDA_VER": "13.4.3",
            "LINUX_VER": "rockylinux8",
            "image_key": f"ci-conda:13-{arch}",
        }
        for arch in arches
    ]


LOGGER_JOB = {
    "id": "rapids-logger--conda-cpp-build",
    "repository": "rapidsai/rapids-logger",
    "project": "rapids-logger",
    "unit": "conda:rapids-logger",
    "family": "conda",
    "entrypoint": "conda-cpp-build-release",
    "identity": {"script": "ci/build_conda.sh", "repo": "rapidsai/rapids-logger"},
    "needs": [],
    "matrix": {"include": rows("amd64", "arm64")},
}
KVIKIO_JOB = {
    "id": "kvikio--cpp-build",
    "repository": "rapidsai/kvikio",
    "project": "kvikio",
    "unit": "conda:kvikio",
    "family": "conda",
    "entrypoint": "conda-cpp-build-release",
    "identity": {"script": "ci/build_cpp.sh", "repo": "rapidsai/kvikio", "node_type": "cpu8"},
    "needs": ["rapids-logger--conda-cpp-build"],
    "matrix": {"include": rows("amd64", "arm64")},
}
MANIFEST = {"schema_version": 1, "jobs": [KVIKIO_JOB, LOGGER_JOB]}


def train_digest(train):
    canonical = subprocess.run(
        [shutil.which("jq") or "jq", "-cSj", "del(.train_sha256)"],
        input=json.dumps(train).encode(),
        capture_output=True,
        check=True,
    ).stdout
    return hashlib.sha256(canonical).hexdigest()


CURRENT = train_digest(TRAIN)


@pytest.fixture
def store(tmp_path, monkeypatch):
    return make_store(tmp_path, monkeypatch)


def make_store(tmp_path, monkeypatch):
    """A fake candidate store holding the current train, every repository bound to this run."""
    fake = tmp_path / "bin" / "aws"
    fake.parent.mkdir()
    fake.write_text(FAKE_AWS)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_S3", str(tmp_path / "s3"))
    monkeypatch.setenv("AWS_CALLS", str(tmp_path / "aws-calls"))
    root = tmp_path / "s3" / "candidate-store"
    put(root, f"train-state/{CURRENT}/release-train.json", json.dumps({**TRAIN, "train_sha256": CURRENT}).encode())
    put(root, f"train-state/{CURRENT}/inputs/locks/index.json", LOCKS_BYTES)
    put(
        root,
        f"train-state/{CURRENT}/scheduler-state.json",
        json.dumps({"workflow_runs": {"rapids-logger": RUN, "kvikio": RUN, "ci-imgs": RUN}}).encode(),
    )
    return root


def put(root: Path, key: str, data: bytes) -> str:
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def get(root: Path, key: str):
    path = root / key
    return json.loads(path.read_text()) if path.is_file() else None


def key_for(tmp_path, job, row, references, s3):
    """The key the plan (and setup) computes for a row consuming these upstream references."""
    workspace = tmp_path / "key-work"
    workspace.mkdir(exist_ok=True)
    train_path = workspace / "release-train.json"
    train_path.write_text(json.dumps({**TRAIN, "train_sha256": CURRENT}))
    build = reuse_plan.build_inputs(TRAIN, reuse_plan._source_inputs(train_path, job["unit"], workspace))
    records = reuse_plan._catalog_records(s3, references)
    return reuse_plan._row_key(job, row, TRAIN, build, LOCKS, records, IMAGES, workspace)


def index_row(root, tmp_path, job, row, *, references=(), run="400", attempt="1", complete=True, kind="conda_cpp"):
    """An earlier run on another train that built the row, indexed it under its key, and (optionally) completed."""
    s3 = S3("candidate-store")
    key, key_record = key_for(tmp_path, job, row, list(references), s3)
    repository = job["repository"].rsplit("/", 1)[-1]
    platform = {"amd64": "linux-64", "arm64": "linux-aarch64"}[row["ARCH"]]
    artifact = f"{repository}_{kind}_{row['ARCH']}"
    digest = hashlib.sha256(f"{repository}/{kind}/{row['ARCH']}/{run}.{attempt}".encode()).hexdigest()
    artifact_key = f"artifacts/{repository}/{digest}"
    package_path = f"{platform}/{repository}-26.12.00-h0.conda"
    payload_sha = put(root, f"{artifact_key}/{package_path}", f"{artifact} bytes".encode())
    index_sha = put(
        root,
        f"{artifact_key}/artifact-index.json",
        json.dumps(
            {
                "schema_version": 3,
                "build_input_digest": digest,
                "source_artifact": artifact,
                "entries": [{"path": package_path, "sha256": payload_sha}],
            }
        ).encode(),
    )
    record_sha = put(root, f"{artifact_key}/build-record.json", b'{"record": true}')
    bundle_key = f"train-state/{EARLIER}/{repository}/{run}.{attempt}/{digest}/release-catalog-entries.{artifact}.json"
    catalog_sha = put(
        root,
        bundle_key,
        json.dumps(
            {
                "source": {
                    "repository": job["repository"],
                    "sha": TRAIN["source_revisions"][job["project"]],
                    "matrix": {"python_version": row["PY_VER"]},
                },
                "entries": [
                    {
                        "release_catalog_key": job["unit"],
                        "path": package_path,
                        "sha256": payload_sha,
                        "package": {"name": repository, "version": "26.12.00", "build": "h0", "platform": platform},
                    }
                ],
            }
        ).encode(),
    )
    reference = {
        "schema_version": 4,
        "producer": "shared-workflows",
        "storage_layout": 2,
        "train_sha256": EARLIER,
        "repository": job["repository"],
        "source_artifact": artifact,
        "source_run_id": run,
        "source_run_attempt": attempt,
        "build_input_digest": digest,
        "artifact_key": artifact_key,
        "build_record_key": f"{artifact_key}/build-record.json",
        "artifact_index_key": f"{artifact_key}/artifact-index.json",
        "bundle_key": bundle_key,
    }
    put(
        root,
        f"artifacts/{repository}/row-reuse-index/{key}/{artifact}/{run}-{attempt}.json",
        json.dumps(
            {
                "schema_version": 1,
                "row_reuse_key": key,
                "key_record": key_record,
                "reference": reference,
                "build_record_sha256": record_sha,
                "artifact_index_sha256": index_sha,
                "catalog_sha256": catalog_sha,
                "same_run_inputs": [],
            }
        ).encode(),
    )
    if complete:
        put(
            root,
            f"train-state/{EARLIER}/completions/{run}.{attempt}.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "train_sha256": EARLIER,
                    "run_id": run,
                    "run_attempt": attempt,
                    "result": "complete",
                }
            ).encode(),
        )
    return reference


def earlier_run(root, tmp_path, *, skip_logger_arch=None, complete=True):
    """Index every row of an earlier complete run: rapids-logger first, then kvikio consuming it."""
    loggers = [
        index_row(root, tmp_path, LOGGER_JOB, row, complete=complete)
        for row in LOGGER_JOB["matrix"]["include"]
        if row["ARCH"] != skip_logger_arch
    ]
    for row in KVIKIO_JOB["matrix"]["include"]:
        index_row(root, tmp_path, KVIKIO_JOB, row, references=loggers, complete=complete)
    return loggers


def run_plan(tmp_path, manifest=MANIFEST, **overrides):
    workspace = tmp_path / "plan-work"
    workspace.mkdir(exist_ok=True)
    arguments = {
        "train_sha256": CURRENT,
        "run_id": RUN,
        "run_attempt": "1",
        "image_map": IMAGES,
        "workspace": workspace,
        **overrides,
    }
    return reuse_plan.plan(S3("candidate-store"), manifest, **arguments)


def test_everything_reused_skips_every_job_and_binds_every_row(store, tmp_path):
    earlier_run(store, tmp_path)
    matrices, reused, outcomes, _ = run_plan(tmp_path)
    assert matrices == {}
    assert reused == ["rapids-logger--conda-cpp-build", "kvikio--cpp-build"]
    assert [outcome for _, _, outcome in outcomes] == ["reused from run 400.1"] * 4
    for repository, arch in (("rapids-logger", "amd64"), ("rapids-logger", "arm64"), ("kvikio", "amd64")):
        binding = get(
            store, f"train-state/{CURRENT}/{repository}/reuse-bindings/{RUN}/{repository}_conda_cpp_{arch}.json"
        )
        assert binding["source_run_id"] == "400"
        assert binding["train_sha256"] == CURRENT


KVIKIO_JAVA_JOB = {
    "id": "kvikio--java-build",
    "repository": "rapidsai/kvikio",
    "project": "kvikio",
    "unit": "maven:kvikio-java",
    "family": "maven",
    "entrypoint": "maven-build-release",
    "identity": {"script": "ci/build_java.sh", "repo": "rapidsai/kvikio", "unit-id": "maven:kvikio-java"},
    "needs": ["kvikio--cpp-build"],
    "matrix": {"include": rows("amd64")},
}


def test_maven_rows_are_keyed_on_their_conda_upstream_and_reused_like_package_rows(store, tmp_path):
    loggers = [index_row(store, tmp_path, LOGGER_JOB, row) for row in LOGGER_JOB["matrix"]["include"]]
    kvikio = [
        index_row(store, tmp_path, KVIKIO_JOB, row, references=loggers) for row in KVIKIO_JOB["matrix"]["include"]
    ]
    # The Maven unit's closure holds conda:rapids-logger as well; only the amd64 packages reach the amd64 row.
    amd64 = [reference for reference in loggers + kvikio if reference["source_artifact"].endswith("_amd64")]
    index_row(store, tmp_path, KVIKIO_JAVA_JOB, KVIKIO_JAVA_JOB["matrix"]["include"][0], references=amd64, kind="java")
    manifest = {"schema_version": 1, "jobs": [KVIKIO_JOB, LOGGER_JOB, KVIKIO_JAVA_JOB]}
    matrices, reused, outcomes, _ = run_plan(tmp_path, manifest)
    assert matrices == {}
    assert reused == ["rapids-logger--conda-cpp-build", "kvikio--cpp-build", "kvikio--java-build"]
    assert [outcome for job, _, outcome in outcomes if job == "kvikio--java-build"] == ["reused from run 400.1"]


def test_a_maven_row_builds_when_its_conda_upstream_builds(store, tmp_path):
    earlier_run(store, tmp_path, skip_logger_arch="amd64")
    manifest = {"schema_version": 1, "jobs": [KVIKIO_JOB, LOGGER_JOB, KVIKIO_JAVA_JOB]}
    matrices, _, _, _ = run_plan(tmp_path, manifest)
    assert matrices["kvikio--java-build"] == {"include": rows("amd64")}


def test_a_run_without_a_completion_record_is_not_reused(store, tmp_path):
    earlier_run(store, tmp_path, complete=False)
    matrices, reused, _, _ = run_plan(tmp_path)
    assert set(matrices) == {"rapids-logger--conda-cpp-build", "kvikio--cpp-build"}
    assert reused == []


def test_a_changed_input_changes_the_key_and_builds(store, tmp_path):
    earlier_run(store, tmp_path)
    changed = {**LOGGER_JOB, "identity": {**LOGGER_JOB["identity"], "script": "ci/build_conda_v2.sh"}}
    matrices, reused, _, _ = run_plan(tmp_path, {"schema_version": 1, "jobs": [KVIKIO_JOB, changed]})
    assert set(matrices) == {"rapids-logger--conda-cpp-build", "kvikio--cpp-build"}
    assert reused == []


def relocked_train(root, locks, *, stored=None):
    """Stage a train like TRAIN whose locks receipt is ``locks`` (an object, or raw bytes); return its digest."""
    data = locks if isinstance(locks, bytes) else json.dumps(locks).encode()
    receipt = {"path": "locks/index.json", "sha256": hashlib.sha256(data).hexdigest()}
    train = {**TRAIN, "input_receipts": {**TRAIN["input_receipts"], "locks": receipt}}
    digest = train_digest(train)
    put(root, f"train-state/{digest}/release-train.json", json.dumps({**train, "train_sha256": digest}).encode())
    if stored is not False:
        put(root, f"train-state/{digest}/inputs/locks/index.json", data if stored is None else stored)
    put(
        root,
        f"train-state/{digest}/scheduler-state.json",
        json.dumps({"workflow_runs": {"rapids-logger": RUN, "kvikio": RUN, "ci-imgs": RUN}}).encode(),
    )
    return digest


def test_a_relock_that_leaves_a_rows_own_locks_alone_still_reuses_it(store, tmp_path):
    # Release run 49716246251: a platform upgrade relocked the train, and every row rebuilt on the new receipt digest
    # though most rows' own locks were unchanged.
    earlier_run(store, tmp_path)
    relocked = json.loads(LOCKS_BYTES)
    for record in relocked["conda"]:
        if record["scope"]["repository"] == "kvikio" and record["scope"]["platform"] == "linux-aarch64":
            record["sha256"] = record["closure_sha256"] = "e" * 64
    for record in relocked["wheel"]:
        record["sha256"] = "e" * 64
    matrices, reused, outcomes, _ = run_plan(tmp_path, train_sha256=relocked_train(store, relocked))
    assert reused == ["rapids-logger--conda-cpp-build"]
    assert {(job, row) for job, row, outcome in outcomes if not outcome.startswith("reused")} == {
        ("kvikio--cpp-build", "13.4.3, 3.12, arm64")
    }
    assert [row["ARCH"] for row in matrices["kvikio--cpp-build"]["include"]] == ["arm64"]


@pytest.mark.parametrize(
    ("change", "stored", "message"),
    [
        # A receipt unlike the one the store fixture already holds for TRAIN, so only this train's staging counts.
        (lambda locks: {**locks, "release_blockers": []}, False, "locks receipt is missing"),
        (lambda locks: {**locks, "release_blockers": []}, b"{}", "does not match the release train"),
        (lambda locks: {**locks, "conda": locks["conda"][1:]}, None, "one build and one host Conda lock"),
        (lambda locks: b"not json", None, "locks receipt is not JSON"),
        (lambda locks: b"[]", None, "locks receipt is not an object"),
    ],
)
def test_a_missing_bad_or_incomplete_locks_receipt_stops_the_plan(store, tmp_path, change, stored, message):
    digest = relocked_train(store, change(json.loads(LOCKS_BYTES)), stored=stored)
    with pytest.raises(reuse_plan.PlanError, match=message):
        run_plan(tmp_path, train_sha256=digest)
    assert not list(store.glob(f"train-state/{digest}/*/reuse-bindings/**/*.json"))


def test_a_row_without_a_digest_pinned_image_builds(store, tmp_path):
    earlier_run(store, tmp_path)
    matrices, reused, outcomes, _ = run_plan(tmp_path, image_map={})
    assert reused == []
    assert {outcome for _, _, outcome in outcomes if outcome.startswith("builds: no reuse key")}
    assert set(matrices) == {"rapids-logger--conda-cpp-build", "kvikio--cpp-build"}


@pytest.mark.parametrize(
    ("state", "message"),
    [
        ({"workflow_runs": {"rapids-logger": RUN}}, "kvikio is bound to run None"),
        ({"workflow_runs": {"rapids-logger": RUN, "kvikio": "499"}}, "kvikio is bound to run '499'"),
    ],
)
def test_a_repository_not_bound_to_this_run_stops_the_plan(store, tmp_path, state, message):
    put(store, f"train-state/{CURRENT}/scheduler-state.json", json.dumps(state).encode())
    with pytest.raises(reuse_plan.PlanError, match=message):
        run_plan(tmp_path)


def test_a_train_that_does_not_match_its_digest_stops_the_plan(store, tmp_path):
    put(store, f"train-state/{CURRENT}/release-train.json", json.dumps({**TRAIN, "release_version": "26.10"}).encode())
    with pytest.raises(reuse_plan.PlanError, match="does not match its digest"):
        run_plan(tmp_path)


@pytest.mark.parametrize(
    ("jobs", "message"),
    [
        ([], "lists no jobs"),
        ([LOGGER_JOB, LOGGER_JOB], "invalid or repeated"),
        ([{**KVIKIO_JOB, "needs": ["missing"]}, LOGGER_JOB], "needs unknown jobs"),
        (
            [
                {**KVIKIO_JOB, "needs": ["rapids-logger--conda-cpp-build"]},
                {**LOGGER_JOB, "needs": ["kvikio--cpp-build"]},
            ],
            "cycle",
        ),
        (
            [{**LOGGER_JOB, "family": "docs", "unit": "docs:rapids-logger"}],
            "conda, wheel, Maven and CI image rows only",
        ),
        ([{**LOGGER_JOB, "identity": {}}], "non-empty object"),
        ([{**LOGGER_JOB, "matrix": {"include": [{"ARCH": "amd64"}]}}], "every row needs"),
    ],
)
def test_a_malformed_manifest_stops_the_plan(store, tmp_path, jobs, message):
    with pytest.raises(reuse_plan.PlanError, match=message):
        run_plan(tmp_path, {"schema_version": 1, "jobs": jobs})


def cli_arguments(tmp_path, manifest, image_map, output, summary):
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    return [
        "--manifest",
        str(tmp_path / "manifest.json"),
        "--image-map",
        json.dumps(image_map),
        "--train-sha256",
        CURRENT,
        "--run-id",
        RUN,
        "--run-attempt",
        "1",
        "--bucket",
        "candidate-store",
        "--github-output",
        str(output),
        "--summary",
        str(summary),
        "--server-url",
        "https://github.com",
        "--repository",
        "rapidsai/release-tracking",
    ]


@pytest.fixture
def cli_store(monkeypatch):
    # The plan runs on boto3 (s3_boto.py, tested on its own); here the same plan runs on the fake AWS CLI store.
    monkeypatch.setattr(reuse_plan, "Boto3S3", S3)


def test_cli_fails_closed_on_a_bad_plan(store, tmp_path, cli_store):
    output = tmp_path / "github-output"
    arguments = cli_arguments(tmp_path, {"schema_version": 1, "jobs": []}, {}, output, tmp_path / "summary.md")
    with pytest.raises(SystemExit, match="reuse plan failed"):
        reuse_plan.main(arguments)
    assert not output.exists()


def test_a_store_error_fails_the_plan_with_its_message(store, tmp_path, monkeypatch):
    from botocore.exceptions import ClientError

    class DeniedS3(S3):
        def get(self, key):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "GetObject")

    monkeypatch.setattr(reuse_plan, "Boto3S3", DeniedS3)
    output = tmp_path / "github-output"
    with pytest.raises(SystemExit, match=r"reuse plan failed: .*AccessDenied"):
        reuse_plan.main(cli_arguments(tmp_path, MANIFEST, IMAGES, output, tmp_path / "summary.md"))
    assert not output.exists()


ACTION = Path(__file__).parents[1] / "candidate-reuse-plan" / "action.yml"


def test_the_action_passes_inputs_through_the_environment_and_pins_its_dependency():
    import yaml

    action = yaml.safe_load(ACTION.read_text())
    for step in action["runs"]["steps"]:
        assert "${{" not in step.get("run", ""), step["name"]
    install = next(step for step in action["runs"]["steps"] if step.get("id") == "install")
    assert "--require-hashes" in install["run"]
    # The interpreter passes as a step output read through env, never through GITHUB_ENV.
    assert "GITHUB_ENV" not in ACTION.read_text()
    plan_step = next(step for step in action["runs"]["steps"] if step.get("id") == "plan")
    assert plan_step["env"]["REUSE_PLAN_PYTHON"] == "${{ steps.install.outputs.python }}"
    requirements = (ACTION.parent / "requirements.txt").read_text()
    assert "packaging==25.0" in requirements
    assert "--hash=sha256:" in requirements
    assert action["outputs"]["matrices"]["value"] == "${{ steps.plan.outputs.matrices }}"
    assert action["outputs"]["reused-jobs"]["value"] == "${{ steps.plan.outputs.reused-jobs }}"


class BarrierS3(S3):
    """Makes the first index listings wait for each other: a plan that decides rows one at a time breaks the barrier."""

    def __init__(self, bucket, parties):
        super().__init__(bucket)
        self.barrier = threading.Barrier(parties, timeout=20)
        self.waiting = parties
        self.lock = threading.Lock()

    def keys(self, prefix):
        if "/row-reuse-index/" in prefix:
            with self.lock:
                wait = self.waiting > 0
                self.waiting -= 1
            if wait:
                self.barrier.wait()
        return super().keys(prefix)


def test_the_rows_of_a_wave_are_decided_at_the_same_time(store, tmp_path):
    # Live, deciding 20 rows one at a time took 167 s (release run 45727545063).
    earlier_run(store, tmp_path)
    workspace = tmp_path / "plan-work"
    workspace.mkdir()
    matrices, reused, _, _ = reuse_plan.plan(
        BarrierS3("candidate-store", parties=2),
        MANIFEST,
        train_sha256=CURRENT,
        run_id=RUN,
        run_attempt="1",
        image_map=IMAGES,
        workspace=workspace,
    )
    assert matrices == {}
    assert reused == ["rapids-logger--conda-cpp-build", "kvikio--cpp-build"]


def test_an_earlier_runs_completion_records_are_listed_once(store, tmp_path):
    earlier_run(store, tmp_path)
    calls = tmp_path / "aws-calls"
    calls.unlink(missing_ok=True)
    run_plan(tmp_path)
    listings = [
        line for line in calls.read_text().splitlines() if "list-objects-v2" in line and "/completions/" in line
    ]
    assert len(listings) == 1, listings


def test_the_action_runs_the_plan_unbuffered_so_its_log_shows_each_row_as_it_is_decided():
    import yaml

    step = next(step for step in yaml.safe_load(ACTION.read_text())["runs"]["steps"] if step.get("id") == "plan")
    assert '"${REUSE_PLAN_PYTHON:?}" -u ' in step["run"]


@pytest.mark.parametrize(
    ("server", "repository"),
    [
        ("", "rapidsai/release-tracking"),
        ("https://github.com", ""),
        ("javascript:x", "rapidsai/release-tracking"),
        ("https://github.com", "../evil"),
    ],
)
def test_the_summary_links_need_a_valid_server_and_repository(store, tmp_path, server, repository):
    (tmp_path / "manifest.json").write_text(json.dumps(MANIFEST))
    output = tmp_path / "github-output"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--manifest",
            str(tmp_path / "manifest.json"),
            "--image-map",
            json.dumps(IMAGES),
            "--train-sha256",
            CURRENT,
            "--run-id",
            RUN,
            "--run-attempt",
            "1",
            "--bucket",
            "candidate-store",
            "--github-output",
            str(output),
            "--summary",
            str(tmp_path / "summary.md"),
            "--server-url",
            server,
            "--repository",
            repository,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert not output.exists()


def changed(record, path, value):
    record = json.loads(json.dumps(record))
    target = record
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    return record


def test_the_plan_uses_more_workers_on_a_bigger_runner(monkeypatch):
    # Each row's AWS CLI calls are mostly process start-up, so rows compete for cores (release run 45736667710:
    # 14 s per row four at a time, 31-34 s eight at a time on a 4-core runner).
    monkeypatch.setattr(reuse_plan.os, "cpu_count", lambda: 16)
    assert reuse_plan._workers() == 32
    monkeypatch.setattr(reuse_plan.os, "cpu_count", lambda: 2)
    assert reuse_plan._workers() == 4
    monkeypatch.setattr(reuse_plan.os, "cpu_count", lambda: None)
    assert reuse_plan._workers() == 2


def test_the_action_checks_its_tools_before_planning(tmp_path):
    import yaml

    steps = yaml.safe_load(ACTION.read_text())["runs"]["steps"]
    check = steps[0]
    assert check["name"] == "Require the plan's tools on this runner"
    empty = tmp_path / "empty-path"
    empty.mkdir()
    (empty / "bash").symlink_to(shutil.which("bash"))
    result = subprocess.run(
        [shutil.which("bash"), "-c", check["run"]],
        env={"PATH": str(empty)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "needs jq" in result.stderr


def test_the_summary_says_when_tooling_is_out_of_the_keys(store, tmp_path):
    development = {**TRAIN, "candidate_build_policy": {"sccache": True, "tooling_in_reuse_keys": False}}
    digest = train_digest(development)
    put(store, f"train-state/{digest}/release-train.json", json.dumps({**development, "train_sha256": digest}).encode())
    put(store, f"train-state/{digest}/inputs/locks/index.json", LOCKS_BYTES)
    put(
        store,
        f"train-state/{digest}/scheduler-state.json",
        json.dumps({"workflow_runs": {"rapids-logger": RUN, "kvikio": RUN}}).encode(),
    )
    workspace = tmp_path / "plan-work"
    workspace.mkdir()
    _, reused, outcomes, _ = reuse_plan.plan(
        S3("candidate-store"),
        MANIFEST,
        train_sha256=digest,
        run_id=RUN,
        run_attempt="1",
        image_map=IMAGES,
        workspace=workspace,
    )
    summary = reuse_plan._summary(
        outcomes, reused, "https://github.com/rapidsai/release-tracking/actions/runs", development=True
    )
    assert "Development: the tooling commits are not in this train's reuse keys" in summary
    assert reuse_plan.tooling_in_keys(development) is False
    assert reuse_plan.tooling_in_keys(TRAIN) is True


def _run_plan_step(tmp_path, **overrides):
    """Run the action's plan step with a recording interpreter; returns (result, argv file, manifest the plan saw)."""
    import yaml

    step = next(step for step in yaml.safe_load(ACTION.read_text())["runs"]["steps"] if step.get("id") == "plan")
    recorded = tmp_path / "argv.json"
    seen = tmp_path / "manifest-seen.json"
    interpreter = tmp_path / "python"
    interpreter.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n' \"$@\" > {recorded}\n"
        'manifest="$(sed -n "/^--manifest$/{n;p;}" ' + str(recorded) + ')"\n'
        f'cp "$manifest" {seen}\n'
    )
    interpreter.chmod(0o755)
    environment = {
        "PATH": os.environ["PATH"],
        "ACTION_PATH": str(ACTION.parent),
        "MODE": "run",
        "MANIFEST": "",
        "MANIFEST_FILE": "",
        "IMAGE_MAP": json.dumps(IMAGES),
        "TRAIN_SHA256": CURRENT,
        "BUCKET": "candidate-store",
        "TRAIN_PREFIX": "train-state",
        "CONTENT_PREFIX": "artifacts",
        "GITHUB_RUN_ID": RUN,
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_OUTPUT": str(tmp_path / "github-output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "REUSE_PLAN_PYTHON": str(interpreter),
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "rapidsai/release-tracking",
        **overrides,
    }
    result = subprocess.run(
        ["/bin/bash", "-c", step["run"]], env=environment, capture_output=True, text=True, check=False
    )
    return result, recorded, seen


def test_the_action_reads_the_manifest_from_a_file_so_its_size_has_no_environment_limit(tmp_path):
    import yaml

    action = yaml.safe_load(ACTION.read_text())
    assert action["inputs"]["manifest-file"]["required"] is False
    assert action["inputs"]["manifest"]["required"] is False
    step = next(step for step in action["runs"]["steps"] if step.get("id") == "plan")
    assert step["env"]["MANIFEST_FILE"] == "${{ inputs.manifest-file }}"
    # Larger than Linux's 128 KiB limit for one environment value, which the manifest input could not exceed.
    large = {**MANIFEST, "padding": "x" * 200_000}
    manifest = tmp_path / "reuse-manifest.json"
    manifest.write_text(json.dumps(large))
    result, recorded, seen = _run_plan_step(tmp_path, MANIFEST_FILE=str(manifest))
    assert result.returncode == 0, result.stderr
    assert json.loads(seen.read_text()) == large
    assert "--manifest" in recorded.read_text().splitlines()


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({}, "exactly one of manifest and manifest-file"),
        ({"MANIFEST": json.dumps(MANIFEST), "MANIFEST_FILE": "reuse-manifest.json"}, "exactly one of manifest"),
        ({"MANIFEST_FILE": "no-such-manifest.json"}, "manifest-file no-such-manifest.json does not exist"),
    ],
)
def test_the_action_refuses_no_manifest_two_manifests_or_a_missing_file(tmp_path, overrides, message):
    result, recorded, _ = _run_plan_step(tmp_path, **overrides)
    assert result.returncode != 0
    assert message in result.stderr
    # The plan never started, so nothing was decided or bound.
    assert not recorded.exists()
    assert not (tmp_path / "github-output").exists()
