# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

_DOWNLOADER = Path(__file__).parents[1] / "release-candidate-dependencies" / "download-from-candidate.sh"


def _stage_same_run_candidate(tmp_path):
    """Stage one committed same-run candidate bundle in a fake S3 tree and return the downloader inputs."""
    import os

    bucket = "candidate-store"
    train_sha256 = "a" * 64
    build_input_digest = "b" * 64
    artifact_digest = build_input_digest
    repository = "rapidsai/kvikio"
    artifact_name = "kvikio_conda_cpp_libkvikio_aarch64_cu12"
    package_path = "linux-aarch64/libkvikio-26.10.0-h1234567_0.conda"
    package_bytes = b"canonical package bytes"
    package_sha256 = hashlib.sha256(package_bytes).hexdigest()
    sbom_path = "release-evidence/libkvikio.cdx.json"
    sbom_bytes = b"canonical SBOM bytes"
    sbom_sha256 = hashlib.sha256(sbom_bytes).hexdigest()
    fake_s3 = tmp_path / "s3"
    train_prefix = f"train-state/{train_sha256}"
    run_prefix = f"{train_prefix}/kvikio/12345.2"
    reference_path = fake_s3 / bucket / run_prefix / build_input_digest / f"bundle-reference.{artifact_name}.json"
    catalog_key = f"{run_prefix}/{build_input_digest}/release-catalog-entries.{artifact_name}.json"
    artifact_key = f"artifacts/kvikio/{artifact_digest}"
    catalog_path = fake_s3 / bucket / catalog_key
    index_path = fake_s3 / bucket / artifact_key / "artifact-index.json"
    package_file = fake_s3 / bucket / artifact_key / package_path
    sbom_file = fake_s3 / bucket / artifact_key / sbom_path
    reference_path.parent.mkdir(parents=True)
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    package_file.parent.mkdir(parents=True)
    sbom_file.parent.mkdir(parents=True)
    reference_path.write_text(
        json.dumps(
            {
                "schema_version": 4,
                "storage_layout": 2,
                "train_sha256": train_sha256,
                "repository": repository,
                "source_artifact": artifact_name,
                "source_run_id": "12345",
                "source_run_attempt": "2",
                "build_input_digest": build_input_digest,
                "artifact_key": artifact_key,
                "artifact_index_key": f"{artifact_key}/artifact-index.json",
                "bundle_key": catalog_key,
            }
        )
    )
    prior_attempt_reference = (
        fake_s3 / bucket / f"{train_prefix}/kvikio/12345.1/{build_input_digest}/bundle-reference.{artifact_name}.json"
    )
    prior_attempt_reference.parent.mkdir(parents=True)
    prior_attempt_reference.write_text('{"source_run_id":"12345","source_run_attempt":"1"}')
    catalog_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {
                    "artifact": artifact_name,
                    "repository": repository,
                    "run_id": "12345",
                    "run_attempt": "2",
                    "sha": "d" * 40,
                },
                "entries": [],
            }
        )
    )
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "build_input_digest": build_input_digest,
                "source_artifact": artifact_name,
                "entries": [
                    {
                        "path": package_path,
                        "sha256": package_sha256,
                        "sbom": {"path": sbom_path, "sha256": sbom_sha256},
                    }
                ],
            }
        )
    )
    package_file.write_bytes(package_bytes)
    sbom_file.write_bytes(sbom_bytes)

    aws = tmp_path / "aws"
    aws.write_text(
        """#!/usr/bin/env python3
import fnmatch
import os
import shutil
import sys
from pathlib import Path
from urllib.parse import urlparse

if sys.argv[1:3] == ["s3api", "list-objects-v2"]:
    import json
    bucket = sys.argv[sys.argv.index("--bucket") + 1]
    prefix = sys.argv[sys.argv.index("--prefix") + 1]
    base = Path(os.environ["FAKE_S3_ROOT"]) / bucket
    keys = sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file())
    print(json.dumps({"Contents": [{"Key": k} for k in keys if k.startswith(prefix)]}))
    sys.exit(0)
_, service, operation, progress, source, destination, *options = sys.argv
assert service == "s3" and operation == "cp" and progress == "--no-progress", sys.argv
parsed = urlparse(source)
source_path = Path(os.environ["FAKE_S3_ROOT"]) / parsed.netloc / parsed.path.lstrip("/")
destination_path = Path(destination)
if "--recursive" in options:
    includes = [options[index + 1] for index, value in enumerate(options[:-1]) if value == "--include"]
    for path in source_path.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(source_path).as_posix()
        if not includes or any(fnmatch.fnmatch(relative, pattern) for pattern in includes):
            target = destination_path / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
else:
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_path, destination_path)
"""
    )
    aws.chmod(0o755)
    output = tmp_path / "download"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "FAKE_S3_ROOT": str(fake_s3),
        "GITHUB_REPOSITORY": repository,
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_SHA": "d" * 40,
        "RELEASE_CANDIDATE_BUCKET": bucket,
        "RELEASE_CANDIDATE_TRAIN_PREFIX": "train-state",
        "RELEASE_CANDIDATE_TRAIN_SHA256": train_sha256,
        "RAPIDS_UNZIP_DIR": str(output),
    }
    return SimpleNamespace(
        env=env,
        artifact_name=artifact_name,
        output=output,
        package_path=package_path,
        package_bytes=package_bytes,
        sbom_path=sbom_path,
        sbom_bytes=sbom_bytes,
        reference_path=reference_path,
        build_input_digest=build_input_digest,
        artifact_key=artifact_key,
        catalog_path=catalog_path,
        sbom_file=sbom_file,
        index_path=index_path,
    )


def _reuse_staged_candidate(staged, *, completion=True, keep_own_reference=False):
    """Turn the staged same-run artifact into one this run reused from run 400.1 of an earlier train."""
    bucket_root = Path(staged.env["FAKE_S3_ROOT"]) / "candidate-store"
    train = staged.env["RELEASE_CANDIDATE_TRAIN_SHA256"]
    earlier = "c" * 64
    digest = staged.build_input_digest
    artifact = staged.artifact_name
    reference = json.loads(staged.reference_path.read_text())
    if not keep_own_reference:
        for path in (bucket_root / f"train-state/{train}/kvikio").glob(
            f"12345.*/{digest}/bundle-reference.{artifact}.json"
        ):
            path.unlink()
    catalog_key = f"train-state/{earlier}/kvikio/400.1/{digest}/release-catalog-entries.{artifact}.json"
    catalog = json.loads(staged.catalog_path.read_text())
    catalog["source"].update(run_id="400", run_attempt="1")
    (bucket_root / catalog_key).parent.mkdir(parents=True)
    (bucket_root / catalog_key).write_text(json.dumps(catalog))
    staged.catalog_path.unlink()
    reference.update(
        source_run_id="400",
        source_run_attempt="1",
        bundle_key=catalog_key,
        reuse={"source_train_sha256": earlier, "artifact_objects": {"k": "v"}},
    )
    reused = bucket_root / f"train-state/{train}/kvikio/400.1/{digest}/bundle-reference.{artifact}.json"
    reused.parent.mkdir(parents=True)
    reused.write_text(json.dumps(reference))
    binding = bucket_root / f"train-state/{train}/kvikio/reuse-bindings/12345/{artifact}.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "train_sha256": train,
                "repository": "rapidsai/kvikio",
                "artifact": artifact,
                "run_id": "12345",
                "source_run_id": "400",
                "source_run_attempt": "1",
                "build_input_digest": digest,
            }
        )
    )
    if completion:
        record = bucket_root / f"train-state/{earlier}/completions/400.1.json"
        record.parent.mkdir(parents=True)
        record.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "train_sha256": earlier,
                    "run_id": "400",
                    "run_attempt": "1",
                    "result": "complete",
                }
            )
        )
    return staged


def test_same_run_downloader_fetches_an_artifact_this_run_reused(tmp_path):
    # A kvikio Python row needs the kvikio C++ artifact; this run reused it from an earlier complete run.
    staged = _reuse_staged_candidate(_stage_same_run_candidate(tmp_path))
    result = _run_same_run_downloader(staged.artifact_name, staged.env)
    assert result.returncode == 0, result.stderr
    assert (staged.output / staged.package_path).read_bytes() == staged.package_bytes


def test_same_run_downloader_refuses_a_reuse_whose_source_run_never_completed(tmp_path):
    staged = _reuse_staged_candidate(_stage_same_run_candidate(tmp_path), completion=False)
    result = _run_same_run_downloader(staged.artifact_name, staged.env)
    assert result.returncode != 0
    assert "no completion record" in result.stderr
    assert not (staged.output / staged.package_path).exists()


def test_same_run_downloader_fetches_a_reuse_whose_incomplete_source_run_verify_recorded(tmp_path):
    # The source run never completed, but its verify job recorded this exact artifact verified.
    staged = _reuse_staged_candidate(_stage_same_run_candidate(tmp_path), completion=False)
    bucket_root = Path(staged.env["FAKE_S3_ROOT"]) / "candidate-store"
    record = bucket_root / f"train-state/{'c' * 64}/verified/kvikio/400.1/{staged.artifact_name}.json"
    record.parent.mkdir(parents=True)
    record.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "train_sha256": "c" * 64,
                "repository": "kvikio",
                "artifact": staged.artifact_name,
                "run_id": "400",
                "run_attempt": "1",
                "build_input_digest": staged.build_input_digest,
                "result": "verified",
            }
        )
    )
    result = _run_same_run_downloader(staged.artifact_name, staged.env)
    assert result.returncode == 0, result.stderr
    assert (staged.output / staged.package_path).read_bytes() == staged.package_bytes
    # A record for another build of the artifact is not this one's.
    record.write_text(record.read_text().replace(staged.build_input_digest, "f" * 64))
    staged.output.rename(tmp_path / "first-download")
    result = _run_same_run_downloader(staged.artifact_name, staged.env)
    assert result.returncode != 0
    assert "no verification record" in result.stderr


def test_same_run_downloader_refuses_an_artifact_both_reused_and_built(tmp_path):
    staged = _reuse_staged_candidate(_stage_same_run_candidate(tmp_path), keep_own_reference=True)
    result = _run_same_run_downloader(staged.artifact_name, staged.env)
    assert result.returncode != 0
    assert "both reused and built" in result.stderr
    assert not (staged.output / staged.package_path).exists()


def test_a_rerun_takes_an_artifact_from_the_attempt_that_built_it(tmp_path):
    # 26.12 release run 45926793154: "Re-run failed jobs" (attempt 2) kept the C++ rows that succeeded in attempt 1,
    # and each Python row consuming one failed: "current candidate run must contain exactly one reference".
    staged = _stage_same_run_candidate(tmp_path)
    env = {**staged.env, "GITHUB_RUN_ATTEMPT": "3"}
    result = _run_same_run_downloader(staged.artifact_name, env)
    assert result.returncode == 0, result.stderr
    assert (staged.output / staged.package_path).read_bytes() == staged.package_bytes


def test_a_rerun_never_takes_an_artifact_from_a_later_attempt(tmp_path):
    staged = _stage_same_run_candidate(tmp_path)
    env = {**staged.env, "GITHUB_RUN_ATTEMPT": "1"}
    result = _run_same_run_downloader(staged.artifact_name, env)
    # Attempt 1's reference is not attempt 2's artifact, so it doesn't match, and attempt 2's is never consulted.
    assert result.returncode != 0
    assert not (staged.output / staged.package_path).exists()


def _run_same_run_downloader(artifact_name, env):
    return subprocess.run([str(_DOWNLOADER), artifact_name], env=env, capture_output=True, text=True, check=False)


def test_same_run_downloader_fetches_exact_reference_and_verifies_canonical_bytes(tmp_path):
    staged = _stage_same_run_candidate(tmp_path)
    env = staged.env
    artifact_name = staged.artifact_name
    output = staged.output
    package_path, package_bytes = staged.package_path, staged.package_bytes
    sbom_path, sbom_bytes, sbom_file = staged.sbom_path, staged.sbom_bytes, staged.sbom_file
    reference_path, catalog_path, index_path = staged.reference_path, staged.catalog_path, staged.index_path
    build_input_digest, artifact_key = staged.build_input_digest, staged.artifact_key

    def run_downloader():
        return subprocess.run([str(_DOWNLOADER), artifact_name], env=env, capture_output=True, text=True, check=False)

    result = run_downloader()

    if result.returncode != 0:
        pytest.fail(result.stderr)
    if (
        result.stdout != str(output)
        or (output / package_path).read_bytes() != package_bytes
        or (output / sbom_path).read_bytes() != sbom_bytes
    ):
        pytest.fail("same-run downloader did not return the verified canonical artifact")

    reference = json.loads(reference_path.read_text())
    reference["artifact_key"] = f"artifacts/another-repository/{build_input_digest}"
    reference_path.write_text(json.dumps(reference))
    wrong_repository_result = run_downloader()
    if (
        wrong_repository_result.returncode == 0
        or "unsafe or inconsistent storage keys" not in wrong_repository_result.stderr
    ):
        pytest.fail("same-run downloader accepted a canonical artifact key for another repository")
    reference["artifact_key"] = artifact_key
    reference["artifact_index_key"] = f"{artifact_key}/other-index.json"
    reference_path.write_text(json.dumps(reference))
    wrong_index_key_result = run_downloader()
    if (
        wrong_index_key_result.returncode == 0
        or "unsafe or inconsistent storage keys" not in wrong_index_key_result.stderr
    ):
        pytest.fail("same-run downloader accepted a noncanonical artifact-index key")
    reference["artifact_index_key"] = f"{artifact_key}/artifact-index.json"
    reference_path.write_text(json.dumps(reference))

    catalog = json.loads(catalog_path.read_text())
    catalog["source"]["artifact"] = "another-artifact"
    catalog_path.write_text(json.dumps(catalog))
    wrong_artifact_result = run_downloader()
    if (
        wrong_artifact_result.returncode == 0
        or "does not match the current repository" not in wrong_artifact_result.stderr
    ):
        pytest.fail("same-run downloader accepted a catalog for another source artifact")

    catalog["source"]["artifact"] = artifact_name
    catalog["source"]["sha"] = "e" * 40
    catalog_path.write_text(json.dumps(catalog))
    wrong_sha_result = run_downloader()
    if (
        wrong_sha_result.returncode == 0
        or "does not match the current repository, run, attempt, and SHA" not in wrong_sha_result.stderr
    ):
        pytest.fail("same-run downloader accepted a catalog from another source SHA")

    catalog["source"]["sha"] = "d" * 40
    catalog_path.write_text(json.dumps(catalog))
    sbom_file.write_bytes(b"changed after canonical indexing")
    changed_result = run_downloader()
    if changed_result.returncode == 0 or "do not match the committed index" not in changed_result.stderr:
        pytest.fail("same-run downloader accepted bytes that disagree with the canonical index")

    index = json.loads(index_path.read_text())
    index["entries"] = []
    index_path.write_text(json.dumps(index))
    empty_index_result = run_downloader()
    if empty_index_result.returncode == 0 or "does not match its committed reference" not in empty_index_result.stderr:
        pytest.fail("same-run downloader accepted an empty canonical artifact index")


def _train_generated_run_env(staged, **producer):
    """A release run executes in release-tracking at its own commit while building the producer's commit."""
    env = {
        **staged.env,
        "GITHUB_REPOSITORY": "rapidsai/release-tracking",
        "GITHUB_SHA": "c" * 40,
    }
    env.update(producer)
    return env


@pytest.mark.parametrize(
    "producer",
    [
        # The action step exports the producer through the environment.
        {"RELEASE_CANDIDATE_PRODUCER_REPOSITORY": "rapidsai/kvikio", "RELEASE_CANDIDATE_PRODUCER_SHA": "d" * 40},
        # The installed rapids-download-from-github helper embeds the values captured at setup.
        {"producer_repository": "rapidsai/kvikio", "producer_sha": "d" * 40},
    ],
)
def test_same_run_downloader_checks_the_producer_sha_in_a_train_generated_run(tmp_path, producer):
    staged = _stage_same_run_candidate(tmp_path)

    result = _run_same_run_downloader(staged.artifact_name, _train_generated_run_env(staged, **producer))

    if result.returncode != 0:
        pytest.fail(result.stderr)
    if (staged.output / staged.package_path).read_bytes() != staged.package_bytes:
        pytest.fail("train-generated downloader did not return the producer's canonical artifact")


def test_same_run_downloader_rejects_a_catalog_bound_to_the_run_repository_sha(tmp_path):
    staged = _stage_same_run_candidate(tmp_path)
    catalog = json.loads(staged.catalog_path.read_text())
    catalog["source"]["sha"] = "c" * 40
    staged.catalog_path.write_text(json.dumps(catalog))
    env = _train_generated_run_env(
        staged,
        RELEASE_CANDIDATE_PRODUCER_REPOSITORY="rapidsai/kvikio",
        RELEASE_CANDIDATE_PRODUCER_SHA="d" * 40,
    )

    result = _run_same_run_downloader(staged.artifact_name, env)

    if result.returncode == 0 or "does not match the current repository, run, attempt, and SHA" not in result.stderr:
        pytest.fail("downloader accepted a catalog bound to the release-tracking commit instead of the producer's")
    if (staged.output / staged.package_path).exists():
        pytest.fail("downloader materialized an artifact from a mismatched catalog")


@pytest.mark.parametrize(
    ("producer", "message"),
    [
        ({"RELEASE_CANDIDATE_PRODUCER_REPOSITORY": "rapidsai/kvikio"}, "producer SHA is required"),
        ({"producer_repository": "rapidsai/kvikio"}, "producer SHA is required"),
        ({"RELEASE_CANDIDATE_PRODUCER_SHA": "d" * 40}, "producer SHA requires a producer repository"),
        (
            {"RELEASE_CANDIDATE_PRODUCER_REPOSITORY": "rapidsai/kvikio", "RELEASE_CANDIDATE_PRODUCER_SHA": "d" * 7},
            "producer SHA must be a full 40-character commit",
        ),
    ],
)
def test_same_run_downloader_rejects_incomplete_producer_identity(tmp_path, producer, message):
    staged = _stage_same_run_candidate(tmp_path)
    env = _train_generated_run_env(staged, **producer)
    aws_log = tmp_path / "aws-called"
    env["PATH"] = f"{_logging_aws(tmp_path, aws_log)}:{env['PATH']}"

    result = _run_same_run_downloader(staged.artifact_name, env)

    if result.returncode == 0 or message not in result.stderr:
        pytest.fail(f"downloader accepted an incomplete producer identity: {result.stderr}")
    if aws_log.exists():
        pytest.fail("downloader reached S3 before validating the producer identity")


def _logging_aws(tmp_path, log_path):
    """Shadow aws with a stub that records any call, so a test can prove no S3 request was made."""
    stub_dir = tmp_path / "logging-aws"
    stub_dir.mkdir()
    stub = stub_dir / "aws"
    stub.write_text(f'#!/usr/bin/env bash\necho "$*" >>"{log_path}"\nexit 97\n')
    stub.chmod(0o755)
    return stub_dir


# The reuse check compares a row's same-run inputs with the current run, so the downloader records exactly what it
# handed the build, and only after the bytes were verified.


def test_same_run_downloader_records_the_artifact_it_consumed(tmp_path):
    staged = _stage_same_run_candidate(tmp_path)
    record = tmp_path / "same-run-inputs.jsonl"
    record.write_text("")
    env = {**staged.env, "RELEASE_CANDIDATE_SAME_RUN_INPUTS": str(record)}
    result = _run_same_run_downloader(staged.artifact_name, env)
    assert result.returncode == 0, result.stderr
    assert [json.loads(line) for line in record.read_text().splitlines()] == [
        {"artifact": staged.artifact_name, "build_input_digest": staged.build_input_digest}
    ]


def test_same_run_downloader_records_an_artifact_this_run_reused_by_its_digest(tmp_path):
    staged = _reuse_staged_candidate(_stage_same_run_candidate(tmp_path))
    record = tmp_path / "same-run-inputs.jsonl"
    record.write_text("")
    result = _run_same_run_downloader(
        staged.artifact_name, {**staged.env, "RELEASE_CANDIDATE_SAME_RUN_INPUTS": str(record)}
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(record.read_text()) == {
        "artifact": staged.artifact_name,
        "build_input_digest": staged.build_input_digest,
    }


def test_same_run_downloader_records_nothing_when_it_fails(tmp_path):
    staged = _reuse_staged_candidate(_stage_same_run_candidate(tmp_path), keep_own_reference=True)
    record = tmp_path / "same-run-inputs.jsonl"
    record.write_text("")
    result = _run_same_run_downloader(
        staged.artifact_name, {**staged.env, "RELEASE_CANDIDATE_SAME_RUN_INPUTS": str(record)}
    )
    assert result.returncode != 0
    assert record.read_text() == ""
