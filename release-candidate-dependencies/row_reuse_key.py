#!/usr/bin/env python3
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""Compute a build row's reuse key: every input that decides its output, and nothing tied to one run.

The key covers the producer commit, the row (unit, family, architecture, CUDA and Python), the build it runs (its
release entrypoint and that workflow's inputs), the train's tooling commits, the frozen build inputs dependency
setup assembled (among them the train's release version and frozen package versions, which the row's packages are
stamped with), the exact upstream artifacts the row consumed and the digest-pinned image the row runs in. A
repository's C++ and Python builds share every row field, so only the build tells them apart. It leaves out run and
attempt IDs, the build timestamp and date, which only stamp versions, the train digest, so a later train can reuse,
and the image map, since the row's own image is already in the key. Every other workflow input is in the key, so a
new input is covered unless it is excluded here on purpose. A row whose image is not a digest-pinned candidate
image, or that names no build, gets no key and is never indexed or reused.

A package row's key holds its own lock records (``row_locks``, from row_key_inputs.py's ``row-locks``: the bootstrap
tools, its repository's build and host Conda locks for its platform and CUDA, its wheel lock), not the digest of the
train's whole locks receipt, which is removed from its build inputs. Relocking leaves a row's key alone unless a lock
the row reads changed (release run 49716246251 rebuilt every row after a platform upgrade relocked the train).

A candidate CI image row (family ``container``, plans/per-row-reuse.md, 4a) runs in no candidate image and consumes
no upstream packages. Its key holds the ci-imgs commit, its matrix row (``image_row``; ``row.image`` names it, so the
upload's per-row history tells ci-conda and ci-wheel apart), the build, the tooling and row_key_inputs.py's image
inputs: its base images by digest, the refresh generation, the build policy and the tooling repositories. An image
whose bases are not all pinned by digest gets no key.

A runner-built rapidsai/docker row likewise holds its own image locks (``row_locks``, from row_key_inputs.py's
``image-locks``: the miniforge, base and notebooks environments and the registry and apt inputs for its architecture,
CUDA version and Python), not the receipt's digest (release run 51140599647 rebuilt all four docker rows when only the
lock index's solve-cache record had changed).

Writes the canonical record to --output and prints its SHA-256, the key.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

PINNED_BASE = re.compile(r"docker\.io/[a-z0-9._/-]+:[A-Za-z0-9._-]{1,128}@sha256:[0-9a-f]{64}\Z")
IMAGE_ROW_FIELDS = ("ARCH", "CUDA_VER", "PYTHON_VER", "IMAGE_REPO", "IMAGE_NAME")
IMAGE = re.compile(r"ghcr\.io/rapidsai/release-candidates/ci-(conda|wheel)@sha256:[0-9a-f]{64}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
TOOLS = ("gha-tools", "shared-actions", "shared-workflows")
ENTRYPOINT = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
# Container units whose image is built on the runner from the train's conda packages and frozen sources, not in a
# candidate CI image and not from pinned base images. Each such row names its own matrix row (``--row-matrix``).
RUNNER_BUILT_UNITS = ("container:rapids-docker",)
# One row builds both base and notebooks, so a row is told apart by its architecture, CUDA and Python (and the rest of
# its matrix entry, which the key records whole); it names no image kind.
RUNNER_BUILT_ROW_FIELDS = ("ARCH", "CUDA_VER", "PYTHON_VER")
RUNNER_BUILT_SOURCES = ("integration",)
RUNNER_BUILT_TOOLS = ("dependency-file-generator", "rapids-metadata")
# row_key_inputs.py IMAGE_LOCK_TARGETS: one lock of each for the docker row's architecture, CUDA version and Python.
IMAGE_LOCK_TARGETS = ("base", "inputs", "miniforge", "notebooks")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
DEVELOPMENT_TOOLING = "excluded for development"


def _load(path: str, description: str) -> dict:
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit(f"{description} is unreadable: {error}") from error
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise SystemExit(f"{description} must be a schema_version 1 object")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("producer-repository", "producer-sha", "unit", "family", "arch", "cuda-version", "python-version"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--implementation-revisions", required=True, help="The train's tooling commits, as JSON.")
    parser.add_argument("--runtime-image", default="", help="The image this row runs in.")
    parser.add_argument("--row-entrypoint", default="", help="The release entrypoint workflow the row runs.")
    parser.add_argument(
        "--row-identity",
        default="",
        help="The release file's static with: values for the row's job, as JSON (candidate-row-identity).",
    )
    parser.add_argument(
        "--image-row", default="", help="A container row's image matrix row, as JSON; --build-inputs are its inputs."
    )
    parser.add_argument(
        "--row-matrix",
        default="",
        help="A runner-built container row's matrix row, as JSON; only for the units in RUNNER_BUILT_UNITS.",
    )
    parser.add_argument("--build-inputs", required=True)
    parser.add_argument("--upstream-inputs", required=True)
    parser.add_argument(
        "--row-locks",
        default="",
        help=(
            "A package row's lock records (row_key_inputs.py row-locks), or a runner-built docker row's image locks "
            "(row_key_inputs.py image-locks); required for both."
        ),
    )
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)

    if SHA.fullmatch(args.producer_sha) is None:
        raise SystemExit("producer SHA must be a full commit")
    try:
        revisions = json.loads(args.implementation_revisions)
    except json.JSONDecodeError as error:
        raise SystemExit("implementation revisions must be JSON") from error
    if (
        not isinstance(revisions, dict)
        or set(revisions) != set(TOOLS)
        or not all(isinstance(value, str) and SHA.fullmatch(value) for value in revisions.values())
    ):
        raise SystemExit("implementation revisions must name exactly the three tooling commits")
    build_inputs = _load(args.build_inputs, "candidate build inputs")
    # A per-release development setting (candidate_build_policy.tooling_in_reuse_keys: false) keys rows without the
    # tooling commits, so rebuilding the release tooling doesn't rebuild every row. build_inputs records the setting,
    # so such keys never equal a normal train's.
    tooling_in_keys = (build_inputs.get("build_policy") or {}).get("tooling_in_reuse_keys", True) is not False
    upstream = _load(args.upstream_inputs, "upstream inputs")
    dependencies = upstream.get("dependencies")
    if not isinstance(dependencies, list):
        raise SystemExit("upstream inputs must list their dependencies")

    if bool(args.row_entrypoint) != bool(args.row_identity):
        raise SystemExit("the row's entrypoint and identity must be given together")
    build = None
    if args.row_entrypoint:
        if ENTRYPOINT.fullmatch(args.row_entrypoint) is None:
            raise SystemExit("the row entrypoint must be a workflow name")
        try:
            identity = json.loads(args.row_identity)
        except json.JSONDecodeError as error:
            raise SystemExit("the row identity must be JSON") from error
        # The generator writes it from the job's static with: values, so it holds only scalars and nothing bound to
        # a run or a train; it is keyed exactly as given.
        if not isinstance(identity, dict) or not identity:
            raise SystemExit("the row identity must be a non-empty object")
        if not all(isinstance(value, (str, bool, int, float)) for value in identity.values()):
            raise SystemExit("the row identity's values must be scalars, as with: values are")
        build = {"entrypoint": args.row_entrypoint, "identity": identity}

    if args.family == "container":
        if args.row_locks and args.unit not in RUNNER_BUILT_UNITS:
            raise SystemExit("a CI image row is keyed without row locks")
    elif args.row_entrypoint and not args.row_locks:
        # Only a row that names its build gets a key; setup computes row locks for exactly those rows.
        raise SystemExit("a package row's key needs its row locks (--row-locks)")
    if args.image_row:
        if args.row_matrix:
            raise SystemExit("a row matrix is only for a runner-built container row, not an image row")
        return _image_key(args, revisions, build_inputs, tooling_in_keys, dependencies, build)
    runner_built = args.family == "container" and args.unit in RUNNER_BUILT_UNITS
    if args.row_matrix and not runner_built:
        raise SystemExit("a row matrix is only for a runner-built container row")
    if runner_built:
        return _runner_built_key(args, revisions, build_inputs, tooling_in_keys, dependencies, build)
    if IMAGE.fullmatch(args.runtime_image) is None:
        print(
            f"no reuse key: {args.runtime_image or 'no image'} is not a digest-pinned candidate image", file=sys.stderr
        )
        return 0
    if build is None:
        print("no reuse key: the row names no build (entrypoint and inputs)", file=sys.stderr)
        return 0
    row_locks = _load(args.row_locks, "row locks")
    if not all(isinstance(row_locks.get(section), list) for section in ("bootstrap_conda", "conda", "wheel")):
        raise SystemExit("row locks must list the row's bootstrap_conda, conda and wheel lock records")
    record = {
        "schema_version": 1,
        "producer": {"repository": args.producer_repository, "sha": args.producer_sha},
        "row": {
            "unit": args.unit,
            "family": args.family,
            "arch": args.arch,
            "cuda_version": args.cuda_version,
            "python_version": args.python_version,
        },
        "build": build,
        "implementation_revisions": revisions if tooling_in_keys else DEVELOPMENT_TOOLING,
        "build_inputs": _without_locks_receipt(build_inputs),
        "row_locks": row_locks,
        "upstream": sorted(dependencies, key=lambda item: json.dumps(item, sort_keys=True)),
        "runtime_image": args.runtime_image,
    }
    return _write(record, args.output)


def _without_locks_receipt(build_inputs: dict) -> dict:
    """The build inputs without the train-wide locks receipt digest: a package row's key holds its own lock records.

    The receipt changes whenever any lock of the train does (release run 49716246251 relocked every repository after
    a platform upgrade and rebuilt every row); the row's own records change only when a lock it reads does.
    """
    train_inputs = build_inputs.get("train_inputs")
    if not isinstance(train_inputs, dict) or not isinstance(train_inputs.get("lock_receipt_sha256"), str):
        raise SystemExit("candidate build inputs must name the train's locks receipt")
    rest = {name: value for name, value in train_inputs.items() if name != "lock_receipt_sha256"}
    return {**build_inputs, "train_inputs": rest}


def _write(record: dict, output: str) -> int:
    data = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    Path(output).write_bytes(data)
    print(hashlib.sha256(data).hexdigest())
    return 0


def _runner_built_key(
    args: argparse.Namespace,
    revisions: dict,
    inputs: dict,
    tooling_in_keys: bool,
    dependencies: list,
    build: dict | None,
) -> int:
    """A runner-built container row's key (rapidsai/docker's images): its matrix row, producer commit, build, tooling,
    the frozen sources it consumes and the exact train conda packages it installs.

    Nothing else tells the rows of one release job apart (every row shares the unit and producer), so the row's own
    matrix entry is required, and a train that records no conda packages or no frozen integration,
    dependency-file-generator or rapids-metadata source is an error, never a key that ignores them.
    """
    if args.runtime_image:
        raise SystemExit("a runner-built container row runs in no candidate image")
    try:
        row = json.loads(args.row_matrix) if args.row_matrix else None
    except json.JSONDecodeError as error:
        raise SystemExit("the row matrix must be JSON") from error
    if (
        not isinstance(row, dict)
        or not all(isinstance(row.get(field), str) and row[field] for field in RUNNER_BUILT_ROW_FIELDS)
        or not all(isinstance(value, (str, bool, int, float)) for value in row.values())
    ):
        raise SystemExit(
            f"a runner-built container row needs its matrix row with {', '.join(RUNNER_BUILT_ROW_FIELDS)} "
            "and only scalar values"
        )
    if (row["ARCH"], row["CUDA_VER"], row["PYTHON_VER"]) != (args.arch, args.cuda_version, args.python_version):
        raise SystemExit("the row matrix's ARCH, CUDA_VER and PYTHON_VER must be the row's")
    source_inputs = inputs.get("source_inputs")
    sources = source_inputs.get("sources") if isinstance(source_inputs, dict) else None
    tools = source_inputs.get("build_tools") if isinstance(source_inputs, dict) else None
    for group, names, label in ((sources, RUNNER_BUILT_SOURCES, "source"), (tools, RUNNER_BUILT_TOOLS, "build tool")):
        for name in names:
            entry = group.get(name) if isinstance(group, dict) else None
            if not isinstance(entry, dict) or SHA.fullmatch(str(entry.get("revision"))) is None:
                raise SystemExit(f"the train does not freeze the {label} {name} this image is built from")
    if not dependencies:
        raise SystemExit("a runner-built container row installs the train's conda packages; none are recorded")
    if build is None:
        print("no reuse key: the row names no build (entrypoint and inputs)", file=sys.stderr)
        return 0
    if not args.row_locks:
        raise SystemExit("a docker row's key needs its image locks (--row-locks from row_key_inputs.py image-locks)")
    image_locks = _image_locks(_load(args.row_locks, "image locks"), args)
    record = {
        "schema_version": 1,
        "producer": {"repository": args.producer_repository, "sha": args.producer_sha},
        "row": {
            "unit": args.unit,
            "family": args.family,
            "arch": args.arch,
            "cuda_version": args.cuda_version,
            "python_version": args.python_version,
        },
        "matrix_row": row,
        "build": build,
        "implementation_revisions": revisions if tooling_in_keys else DEVELOPMENT_TOOLING,
        "build_inputs": _without_locks_receipt(inputs),
        "row_locks": image_locks,
        "upstream": sorted(dependencies, key=lambda item: json.dumps(item, sort_keys=True)),
    }
    return _write(record, args.output)


def _image_locks(locks: object, args: argparse.Namespace) -> dict:
    """The docker row's image locks as row_key_inputs.py image-locks gives them: one of each target, the row's scope."""
    records = locks.get("image") if isinstance(locks, dict) else None
    if not isinstance(locks, dict) or set(locks) != {"schema_version", "image"} or not isinstance(records, list):
        raise SystemExit("a docker row's image locks must hold exactly schema_version and image")
    scope = {"arch": args.arch, "cuda": args.cuda_version, "python": args.python_version}
    targets = []
    for record in records:
        found = record.get("scope") if isinstance(record, dict) else None
        if (
            not isinstance(found, dict)
            or {name: found.get(name) for name in scope} != scope
            or not isinstance(record.get("path"), str)
            or SHA256.fullmatch(str(record.get("sha256"))) is None
        ):
            raise SystemExit(f"a docker row's image lock is not one of its own ({scope}) with a path and sha256")
        targets.append(found.get("target"))
    if sorted(map(str, targets)) != list(IMAGE_LOCK_TARGETS):
        raise SystemExit(f"a docker row's image locks must be one of each of {', '.join(IMAGE_LOCK_TARGETS)}")
    return locks


def _image_key(
    args: argparse.Namespace,
    revisions: dict,
    inputs: dict,
    tooling_in_keys: bool,
    dependencies: list,
    build: dict | None,
) -> int:
    """A candidate CI image row's key: its row, ci-imgs commit, build, tooling and image inputs."""
    if args.family != "container":
        raise SystemExit("only a container row has an image row")
    if args.runtime_image:
        raise SystemExit("a candidate image row runs in no candidate image")
    if dependencies:
        raise SystemExit("a candidate image row consumes no upstream packages")
    try:
        row = json.loads(args.image_row)
    except json.JSONDecodeError as error:
        raise SystemExit("the image row must be JSON") from error
    if (
        not isinstance(row, dict)
        or not all(isinstance(row.get(field), str) and row[field] for field in IMAGE_ROW_FIELDS)
        or not all(isinstance(value, (str, bool, int, float)) for value in row.values())
    ):
        raise SystemExit(f"the image row needs {', '.join(IMAGE_ROW_FIELDS)} and only scalar values")
    if (row["ARCH"], row["CUDA_VER"], row["PYTHON_VER"]) != (args.arch, args.cuda_version, args.python_version):
        raise SystemExit("the image row's ARCH, CUDA_VER and PYTHON_VER must be the row's")
    variant = row["IMAGE_NAME"].removeprefix(f"rapidsai/{row['IMAGE_REPO']}:")
    if row["IMAGE_REPO"] not in ("ci-conda", "ci-wheel") or variant == row["IMAGE_NAME"]:
        raise SystemExit("the image row must name rapidsai/<ci-conda|ci-wheel>:<variant>")
    bases = inputs.get("base_images")
    if (
        not isinstance(bases, dict)
        or not bases
        or not all(isinstance(value, str) and PINNED_BASE.fullmatch(value) for value in bases.values())
    ):
        print("no reuse key: the image's base images are not all pinned by digest", file=sys.stderr)
        return 0
    if build is None:
        print("no reuse key: the row names no build (entrypoint and inputs)", file=sys.stderr)
        return 0
    record = {
        "schema_version": 1,
        "producer": {"repository": args.producer_repository, "sha": args.producer_sha},
        "row": {
            "unit": args.unit,
            "family": args.family,
            "arch": args.arch,
            "cuda_version": args.cuda_version,
            "python_version": args.python_version,
            "image": f"{row['IMAGE_REPO']}:{variant}-{row['ARCH']}",
        },
        "image_row": row,
        "build": build,
        "implementation_revisions": revisions if tooling_in_keys else DEVELOPMENT_TOOLING,
        "build_inputs": inputs,
        "upstream": [],
    }
    return _write(record, args.output)


if __name__ == "__main__":
    sys.exit(main())
