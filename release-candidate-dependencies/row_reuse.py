#!/usr/bin/env python3
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""Reuse a build row's artifacts from the newest earlier complete run with the same reuse key, or report a miss.

Dependency setup computed the row's key from every input that decides its output. Each earlier upload filed its
artifact under ``<content prefix>/<repository>/row-reuse-index/<key>/<artifact>/<run>-<attempt>.json``. A run is
taken only if, for every artifact it indexed under the key:

- the pointer's key record is exactly this row's;
- the run left a completion record (``completions/<run>.<attempt>.json``) in its train, from the same or a later
  attempt, or its verify job recorded this exact artifact verified (``verified/<repository>/<run>.<attempt>/
  <artifact>.json``), which it does for every artifact it checked even when the run did not complete;
- its build record, artifact index and catalog still have the checksums recorded at upload, and every indexed
  payload still has the checksum its index names (whose S3 versions are recorded as reuse evidence);
- every artifact of this repository that the row consumed from its own run (``same_run_inputs``, recorded by the
  same-run downloader: kvikio Python consumes kvikio C++) has the same build input digest in this run, whether this
  run built it or reused it. The key cannot hold these: other rows of the repository may still be uploading when
  setup computes it, but the rows a row consumes always finished before it started.

Otherwise the next older run is tried, and with none the row builds. On a hit the reused references are written
into this train and this run's reuse bindings name them (``reference-binding.sh`` admits exactly those); both are
immutable, so a later attempt of the run reusing the same run again is a no-op. An earlier run of this same train
already left its original reference where the copy would go, so nothing is copied: the binding names that
reference, which must be exactly the one the index entry recorded. Writes ``reused=true|false`` and,
on a hit, ``run=<run>.<attempt>`` to --github-output.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import re
import subprocess  # nosec B404 - the AWS CLI with fixed arguments
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

HEX64 = re.compile(r"[0-9a-f]{64}\Z")
RUN = re.compile(r"([0-9]+)-([0-9]+)\.json\Z")
SAFE = re.compile(r"[A-Za-z0-9_.-]+\Z")


class Miss(Exception):
    """This candidate run cannot be reused."""


# What the AWS CLI prints for an object that does not exist: head-object says "(404) ... Not Found", get-object says
# "(NoSuchKey)". Anything else (throttling, expired credentials) is a failure, not a miss.
NOT_FOUND = re.compile(r"\(404\)|\(NoSuchKey\)|\bNot Found\b")
# The build roles may list the bucket only under a prefix (their s3:ListBucket carries an s3:prefix condition), and S3
# tells a caller who may not list that a missing object is 403 AccessDenied, not 404. A denied read is therefore a
# miss only when a listing under the key itself, which those roles may make, shows the object is not there.
DENIED = re.compile(r"\(403\)|\(AccessDenied\)|\bForbidden\b")
PRECONDITION_FAILED = re.compile(r"\(PreconditionFailed\)|\(412\)")


class S3:
    def __init__(self, bucket: str) -> None:
        self.bucket = bucket
        self.completed: dict[tuple[str, str, str, str], bool] = {}
        self.completed_lock = threading.Lock()

    def _aws(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["aws", "s3api", *args], capture_output=True, text=True, check=False)  # noqa: S603, S607 # nosec B603 B607

    def keys(self, prefix: str) -> list[str]:
        result = self._aws("list-objects-v2", "--bucket", self.bucket, "--prefix", prefix, "--output", "json")
        if result.returncode != 0:
            raise SystemExit(f"cannot list s3://{self.bucket}/{prefix}: {result.stderr.strip()}")
        return [item["Key"] for item in (json.loads(result.stdout or "{}") or {}).get("Contents", [])]

    def _missing(self, key: str, stderr: str) -> bool:
        """Whether a failed read of ``key`` means the object does not exist; a failed listing raises."""
        if NOT_FOUND.search(stderr):
            return True
        return bool(DENIED.search(stderr)) and key not in self.keys(key)

    def head(self, key: str) -> dict[str, Any] | None:
        result = self._aws("head-object", "--bucket", self.bucket, "--key", key, "--checksum-mode", "ENABLED")
        if result.returncode != 0:
            if self._missing(key, result.stderr):
                return None
            raise SystemExit(f"cannot head s3://{self.bucket}/{key}: {result.stderr.strip()}")
        return json.loads(result.stdout)

    def get(self, key: str) -> bytes | None:
        with tempfile.NamedTemporaryFile() as handle:
            result = self._aws("get-object", "--bucket", self.bucket, "--key", key, handle.name)
            if result.returncode != 0:
                if self._missing(key, result.stderr):
                    return None
                raise SystemExit(f"cannot get s3://{self.bucket}/{key}: {result.stderr.strip()}")
            return Path(handle.name).read_bytes()

    def put_once(self, key: str, data: bytes) -> None:
        with tempfile.NamedTemporaryFile() as handle:
            Path(handle.name).write_bytes(data)
            result = self._aws(
                "put-object", "--bucket", self.bucket, "--key", key, "--body", handle.name, "--if-none-match", "*"
            )
        if result.returncode == 0:
            return
        if not PRECONDITION_FAILED.search(result.stderr):
            raise SystemExit(f"cannot write s3://{self.bucket}/{key}: {result.stderr.strip()}")
        if self.get(key) != data:
            raise SystemExit(f"s3://{self.bucket}/{key} already exists with different content")


def _checksum(hex_digest: str) -> str:
    return base64.b64encode(bytes.fromhex(hex_digest)).decode()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _json(s3: S3, key: str) -> Any:
    data = s3.get(key)
    if data is None:
        raise Miss(f"{key} is missing")
    try:
        return json.loads(data)
    except json.JSONDecodeError as error:
        raise Miss(f"{key} is not JSON") from error


def _unchanged(s3: S3, key: str, sha256: str) -> dict[str, Any]:
    head = s3.head(key)
    if head is None or not HEX64.fullmatch(sha256) or head.get("ChecksumSHA256") != _checksum(sha256):
        raise Miss(f"{key} is missing or changed")
    return head


def _completed(s3: S3, train_prefix: str, train: str, run: str, attempt: str) -> bool:
    # Completion records are written once and never change, so one store asks about each run once: the reuse plan
    # checks the same earlier run for every row it reuses from it.
    identity = (train_prefix, train, run, attempt)
    with s3.completed_lock:
        if identity not in s3.completed:
            s3.completed[identity] = _completion_recorded(s3, train_prefix, train, run, attempt)
        return s3.completed[identity]


def _completion_recorded(s3: S3, train_prefix: str, train: str, run: str, attempt: str) -> bool:
    prefix = f"{train_prefix}/{train}/completions/{run}."
    for key in s3.keys(prefix):
        recorded = key.removeprefix(prefix).removesuffix(".json")
        if not recorded.isdigit() or int(recorded) < int(attempt):
            continue
        record = json.loads(s3.get(key) or b"null")
        if record == {
            "schema_version": 1,
            "train_sha256": train,
            "run_id": run,
            "run_attempt": recorded,
            "result": "complete",
        }:
            return True
    return False


def _verified(s3: S3, train_prefix: str, train: str, reference: dict[str, Any]) -> bool:
    """Whether ``train``'s verify job recorded this exact artifact verified, though its run may not have completed.

    Verify writes ``verified/<repository>/<run>.<attempt>/<artifact>.json`` (If-None-Match, controller role) for each
    artifact it fully checked, even in a run where another row failed or that was cancelled, so those rows stay
    reusable. The record must name this artifact's run, attempt and build input digest exactly.
    """
    repository = str(reference.get("repository", "")).rsplit("/", 1)[-1]
    run, attempt = str(reference.get("source_run_id")), str(reference.get("source_run_attempt"))
    artifact, digest = reference.get("source_artifact"), reference.get("build_input_digest")
    if not (SAFE.fullmatch(repository) and SAFE.fullmatch(str(artifact)) and run.isdigit() and attempt.isdigit()):
        return False
    data = s3.get(f"{train_prefix}/{train}/verified/{repository}/{run}.{attempt}/{artifact}.json")
    try:
        record = json.loads(data) if data is not None else None
    except json.JSONDecodeError:
        return False
    return record == {
        "schema_version": 1,
        "train_sha256": train,
        "repository": repository,
        "artifact": artifact,
        "run_id": run,
        "run_attempt": attempt,
        "build_input_digest": digest,
        "result": "verified",
    }


def _current_digest(s3: S3, args: argparse.Namespace, artifact: str) -> str:
    """The build input digest this run has for one of its repository's artifacts, built or reused, or raise Miss."""
    base = f"{args.train_prefix}/{args.train_sha256}/{args.repository.rsplit('/', 1)[-1]}"
    digests = []
    binding = s3.get(f"{base}/reuse-bindings/{args.run_id}/{artifact}.json")
    if binding is not None:
        try:
            digests.append(json.loads(binding).get("build_input_digest"))
        except (json.JSONDecodeError, AttributeError) as error:
            raise Miss(f"same-run input {artifact} has a malformed reuse binding in this run") from error
    # The newest attempt of this run, up to this one, that built it: "Re-run failed jobs" keeps the rows that
    # succeeded in an earlier attempt (26.12 release run 45926793154), as the downloader and collection read them.
    for attempt in range(int(args.run_attempt), 0, -1):
        prefix = f"{base}/{args.run_id}.{attempt}/"
        built = [
            parts[0]
            for parts in (key.removeprefix(prefix).split("/") for key in s3.keys(prefix))
            if len(parts) == 2 and parts[1] == f"bundle-reference.{artifact}.json"
        ]
        if built:
            digests.extend(built)
            break
    if len(digests) != 1 or not HEX64.fullmatch(str(digests[0])):
        raise Miss(f"same-run input {artifact} is not exactly one artifact in this run")
    return digests[0]


def _same_run_inputs_match(s3: S3, args: argparse.Namespace, pointer: dict, run: str, attempt: str) -> None:
    """Raise Miss unless every same-run input the earlier row consumed has the same digest in this run."""
    inputs = pointer.get("same_run_inputs")
    if not isinstance(inputs, list) or not all(
        isinstance(entry, dict)
        and set(entry) == {"artifact", "build_input_digest"}
        and SAFE.fullmatch(str(entry["artifact"]))
        and HEX64.fullmatch(str(entry["build_input_digest"]))
        for entry in inputs
    ):
        raise Miss(f"run {run}.{attempt} recorded no valid same-run inputs")
    for entry in inputs:
        if _current_digest(s3, args, entry["artifact"]) != entry["build_input_digest"]:
            raise Miss(f"same-run input {entry['artifact']} was built differently in this run")


def _verify(s3: S3, args: argparse.Namespace, key_record: Any, artifact: str, pointer: Any, run: str, attempt: str):
    """Return the reused reference for one indexed artifact of a candidate run, or raise Miss."""
    reference = pointer.get("reference") if isinstance(pointer, dict) else None
    if (
        not isinstance(reference, dict)
        or pointer.get("schema_version") != 1
        or pointer.get("row_reuse_key") != args.key
        or pointer.get("key_record") != key_record
        or reference.get("repository") != args.repository
        or reference.get("source_artifact") != artifact
        or (reference.get("source_run_id"), reference.get("source_run_attempt")) != (run, attempt)
        or reference.get("storage_layout") != 2
        or not HEX64.fullmatch(str(reference.get("train_sha256")))
        or not HEX64.fullmatch(str(reference.get("build_input_digest")))
    ):
        raise Miss(f"index entry for {artifact} in run {run}.{attempt} does not describe this row")
    if not (
        _completed(s3, args.train_prefix, reference["train_sha256"], run, attempt)
        or _verified(s3, args.train_prefix, reference["train_sha256"], reference)
    ):
        raise Miss(f"run {run}.{attempt} has no completion record, and verify recorded no check of {artifact}")
    _same_run_inputs_match(s3, args, pointer, run, attempt)
    artifact_key = reference.get("artifact_key")
    if reference.get("artifact_index_key") != f"{artifact_key}/artifact-index.json":
        raise Miss(f"index entry for {artifact} names an inconsistent artifact index")
    _unchanged(s3, reference.get("build_record_key", ""), pointer.get("build_record_sha256", ""))
    _unchanged(s3, reference["artifact_index_key"], pointer.get("artifact_index_sha256", ""))
    _unchanged(s3, reference.get("bundle_key", ""), pointer.get("catalog_sha256", ""))
    index = _json(s3, reference["artifact_index_key"])
    entries = index.get("entries") if isinstance(index, dict) else None
    if (
        not isinstance(entries, list)
        or not entries
        or index.get("build_input_digest") != reference["build_input_digest"]
    ):
        raise Miss(f"artifact index for {artifact} is not this build's")
    objects = {}
    for entry in entries:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str) or path.startswith("/") or ".." in path.split("/"):
            raise Miss(f"artifact index for {artifact} has an unsafe path")
        key = f"{artifact_key}/{path}"
        head = _unchanged(s3, key, str(entry.get("sha256")))
        if not head.get("VersionId"):
            raise Miss(f"{key} has no object version")
        objects[key] = {"version_id": head["VersionId"], "sha256": entry["sha256"], "size": int(head["ContentLength"])}
    if reference["train_sha256"] == args.train_sha256:
        # An earlier run of this same train: its own reference already sits where a copy would go. Bind to it
        # as it is, and only if it is exactly the reference the index entry recorded.
        repository_name = args.repository.rsplit("/", 1)[-1]
        original = (
            f"{args.train_prefix}/{args.train_sha256}/{repository_name}/{run}.{attempt}/"
            f"{reference['build_input_digest']}/bundle-reference.{artifact}.json"
        )
        if _json(s3, original) != reference:
            raise Miss(f"{original} is not the reference run {run}.{attempt} indexed")
        return reference
    return {
        **reference,
        "train_sha256": args.train_sha256,
        "reuse": {"source_train_sha256": reference["train_sha256"], "artifact_objects": objects},
    }


def find_reuse(s3: S3, args: argparse.Namespace, key_record: Any) -> tuple[str, str, dict[str, Any]] | None:
    """The newest earlier complete run indexed under the row's key, as (run, attempt, references), or None.

    Index entries of the current run, any attempt, are ignored: a run never reuses itself.

    ``args`` names the row: key, repository, train_sha256, run_id, run_attempt, train_prefix and content_prefix.
    """
    repository_name = args.repository.rsplit("/", 1)[-1]
    prefix = f"{args.content_prefix}/{repository_name}/row-reuse-index/{args.key}/"
    runs: dict[tuple[int, int], dict[str, str]] = {}
    for key in s3.keys(prefix):
        parts = key.removeprefix(prefix).split("/")
        match = RUN.fullmatch(parts[-1]) if len(parts) == 2 else None
        if match is None or not SAFE.fullmatch(parts[0]):
            continue
        if match[1] == args.run_id:
            # Never this run's own earlier attempt: a binding that names the run itself is refused downstream and,
            # being write-once, would leave the run unable to recover.
            continue
        runs.setdefault((int(match[1]), int(match[2])), {})[parts[0]] = key

    for (run_number, attempt_number), artifacts in sorted(runs.items(), reverse=True):
        run, attempt = str(run_number), str(attempt_number)
        try:
            reused = {
                artifact: _verify(s3, args, key_record, artifact, _json(s3, key), run, attempt)
                for artifact, key in sorted(artifacts.items())
            }
        except Miss as miss:
            print(f"Not reusing run {run}.{attempt}: {miss}", file=sys.stderr)
            continue
        return run, attempt, reused
    return None


def bind_reuse(s3: S3, args: argparse.Namespace, chosen: tuple[str, str, dict[str, Any]]) -> dict[str, dict]:
    """Write the reused references into this train and this run's reuse bindings; return the bound references."""
    run, attempt, reused = chosen
    repository_name = args.repository.rsplit("/", 1)[-1]
    base = f"{args.train_prefix}/{args.train_sha256}/{repository_name}"
    for artifact, reference in reused.items():
        digest = reference["build_input_digest"]
        if "reuse" in reference:
            s3.put_once(f"{base}/{run}.{attempt}/{digest}/bundle-reference.{artifact}.json", _canonical(reference))
        binding = {
            "schema_version": 1,
            "train_sha256": args.train_sha256,
            "repository": args.repository,
            "artifact": artifact,
            "run_id": args.run_id,
            "source_run_id": run,
            "source_run_attempt": attempt,
            "build_input_digest": digest,
        }
        s3.put_once(f"{base}/reuse-bindings/{args.run_id}/{artifact}.json", _canonical(binding))
        print(f"Reused {artifact} from run {run}.{attempt}.")
    return reused


def fetch_payloads(s3: S3, reused: dict[str, dict[str, Any]], patterns: list[str], destination: Path) -> list[str]:
    """Copy the reused artifacts' payloads whose names match a pattern into ``destination``; return their names.

    For a row whose consumers need a small payload of the reused artifact (a docker image row's image record) in this
    run. Each payload is read from the artifact the earlier run indexed and must hash to the checksum that run's
    artifact index recorded, or the row fails. Nothing is written unless every payload is verified and none would
    replace a different file; no match at all is an error, since the row then supplies nothing.
    """
    found: dict[str, bytes] = {}
    for artifact, reference in sorted(reused.items()):
        index = _json(s3, reference["artifact_index_key"])
        for entry in index["entries"]:
            path = entry["path"]
            if "/" in path or not any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns):
                continue
            data = s3.get(f"{reference['artifact_key']}/{path}")
            if data is None or hashlib.sha256(data).hexdigest() != entry.get("sha256"):
                raise SystemExit(f"reused payload {path} of {artifact} is missing or differs from its artifact index")
            if path in found and found[path] != data:
                raise SystemExit(f"two reused artifacts have a different {path}")
            found[path] = data
    if not found:
        raise SystemExit(f"the reused artifacts hold no payload matching {' '.join(patterns)}")
    for name, data in found.items():
        target = destination / name
        if target.exists() and target.read_bytes() != data:
            raise SystemExit(f"{target} already exists with different content")
    destination.mkdir(parents=True, exist_ok=True)
    for name, data in found.items():
        (destination / name).write_bytes(data)
    return sorted(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("key", "key-file", "repository", "run-id", "run-attempt", "train-sha256", "bucket", "github-output"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--train-prefix", default="train-state")
    parser.add_argument("--content-prefix", default="artifacts")
    parser.add_argument(
        "--fetch-payloads",
        nargs="+",
        default=[],
        metavar="PATTERN",
        help="On a hit, copy the reused artifacts' payloads with a matching file name into --into.",
    )
    parser.add_argument("--into", type=Path, help="The directory --fetch-payloads writes to.")
    parser.add_argument(
        "--unplanned",
        action="store_true",
        help="The row is not in the release run's reuse plan (rapidsai/docker's images), so reusing it is expected.",
    )
    args = parser.parse_args(argv)
    if bool(args.fetch_payloads) != bool(args.into):
        raise SystemExit("--fetch-payloads and --into are given together")
    if not all(pattern and "/" not in pattern and pattern not in (".", "..") for pattern in args.fetch_payloads):
        raise SystemExit("--fetch-payloads takes plain file name patterns, with no directory part")
    record_bytes = Path(args.key_file).read_bytes()
    if not HEX64.fullmatch(args.key) or hashlib.sha256(record_bytes).hexdigest() != args.key:
        raise SystemExit("the row reuse key does not match its key record")
    if not (
        HEX64.fullmatch(args.train_sha256)
        and args.run_id.isdigit()
        and args.run_attempt.isdigit()
        and "/" in args.repository
    ):
        raise SystemExit("invalid train, run or repository")
    if not SAFE.fullmatch(args.repository.rsplit("/", 1)[-1]):
        raise SystemExit("unsafe repository name")
    s3 = S3(args.bucket)
    chosen = find_reuse(s3, args, json.loads(record_bytes))
    with Path(args.github_output).open("a") as output:
        if chosen is None:
            print("No earlier complete build of this row; it builds.")
            output.write("reused=false\n")
            return 0
        bind_reuse(s3, args, chosen)
        # The release run's plan takes the rows it reuses out of the build matrix, so a row that reuses here was
        # planned to build for a reason that was not so. Planning run 50939525338 predicted 56 builds that all reused
        # here, and nothing on the run page said so; an annotation is listed there.
        if not args.unplanned:
            print(
                "::notice title=Planned build reused::The reuse plan said this row builds, but run "
                f"{chosen[0]}.{chosen[1]} has a build with the same reuse key; reused {', '.join(sorted(chosen[2]))}."
            )
        if args.fetch_payloads:
            for name in fetch_payloads(s3, chosen[2], args.fetch_payloads, args.into):
                print(f"Fetched {name} from run {chosen[0]}.{chosen[1]}.")
        output.write(f"reused=true\nrun={chosen[0]}.{chosen[1]}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
