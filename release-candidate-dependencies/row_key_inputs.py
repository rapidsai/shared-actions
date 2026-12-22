#!/usr/bin/env python3
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""The build inputs and upstream inputs a build row's reuse key hashes, and a candidate image row's inputs.

Dependency setup writes them for the rows that run, and the reuse plan computes them for every row before any build
job starts (plans/per-row-reuse.md, 4b). Both call this module, so a row gets the same key either way.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_TOOLS = ("gha-tools", "shared-actions", "shared-workflows")
_DEFAULT_REPOSITORIES = {tool: f"rapidsai/{tool}" for tool in _TOOLS}


def _build_policy(train: dict[str, Any]) -> dict[str, bool]:
    policy = train.get("candidate_build_policy")
    sccache = policy.get("sccache") if isinstance(policy, dict) else None
    if not isinstance(sccache, bool):
        raise ValueError("release train must declare candidate_build_policy.sccache as true or false")
    unknown = sorted(set(policy) - {"sccache", "tooling_in_reuse_keys"})
    if unknown:
        raise ValueError(f"release train has unknown candidate_build_policy settings: {', '.join(unknown)}")
    tooling_in_keys = policy.get("tooling_in_reuse_keys", True)
    if not isinstance(tooling_in_keys, bool):
        raise ValueError("candidate_build_policy.tooling_in_reuse_keys must be true or false")
    build_policy: dict[str, bool] = {"sccache": sccache}
    if not tooling_in_keys:
        # A development setting: row_reuse_key.py then keys rows without the tooling commits. Recording it here keeps
        # those keys apart from every normal train's; the normal setting is left out so existing keys don't change.
        build_policy["tooling_in_reuse_keys"] = False
    return build_policy


def _repositories(train: dict[str, Any]) -> dict[str, str]:
    repositories = train.get("build_implementation_repositories", _DEFAULT_REPOSITORIES)
    if (
        not isinstance(repositories, dict)
        or sorted(repositories) != sorted(_TOOLS)
        or not all(isinstance(value, str) and _REPOSITORY.fullmatch(value) for value in repositories.values())
        or not all(repositories[tool].endswith(f"/{tool}") for tool in _TOOLS)
    ):
        raise ValueError("release train has invalid build_implementation_repositories")
    return repositories


_RELEASE_VERSION = re.compile(r"[0-9]{2}\.[0-9]{2}\Z")


def versions(train: dict[str, Any]) -> dict[str, Any]:
    """The versions setup gives a row's build, which stamps them into its packages.

    The train's YY.MM release version and the frozen family and unit package versions, validated as setup.sh validates
    them before exporting RAPIDS_RELEASE_CANDIDATE_VERSION and RAPIDS_RELEASE_CANDIDATE_UNIT_VERSIONS. A row's own unit
    version (RAPIDS_RELEASE_CANDIDATE_UNIT_VERSION) and a wheel's CMake source version are selected from these, and a
    build may read another unit's version from them to pin it. So a train that changes only versions, such as alpha to
    final on the same commits, keys every row anew instead of reusing packages stamped with the old version. The whole
    maps are keyed, not only the row's unit, so the inputs stay train-wide (release-scripts compares them for a
    repository's several units) and cover what a build reads of other units. The contract's source tag is not given to
    the build and is left out.
    """
    release_version = train.get("release_version")
    if not isinstance(release_version, str) or _RELEASE_VERSION.fullmatch(release_version) is None:
        raise ValueError("release train has no valid release_version")
    contract = train.get("version_contract", {})
    if not isinstance(contract, dict):
        raise ValueError("release train version_contract must be an object")
    maps = {}
    for name in ("package_versions", "unit_package_versions"):
        value = contract.get(name, {})
        if not isinstance(value, dict) or not all(isinstance(version, str) and version for version in value.values()):
            raise ValueError(f"release train version_contract.{name} must map names to version strings")
        maps[name] = dict(value)
    return {"release_version": release_version, **maps}


def build_inputs(train: dict[str, Any], source_inputs: dict[str, Any]) -> dict[str, Any]:
    """The train-wide inputs of one unit's build: receipts, build policy, tooling repositories, versions and sources."""
    receipts = train.get("input_receipts")
    if not isinstance(receipts, dict):
        raise ValueError("release train must contain checksum-addressed input receipts; regenerate the train")
    digests = {}
    for name in ("locks", "variants"):
        receipt = receipts.get(name)
        digest = receipt.get("sha256") if isinstance(receipt, dict) else None
        if not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
            raise ValueError(f"release train contains an unsafe {name} receipt reference")
        digests[name] = digest
    return {
        "schema_version": 1,
        "train_inputs": {"lock_receipt_sha256": digests["locks"], "variant_receipt_sha256": digests["variants"]},
        "build_policy": _build_policy(train),
        "build_implementation_repositories": _repositories(train),
        "source_inputs": source_inputs,
        "versions": versions(train),
    }


# The sections of the train's locks receipt each family of package row may read in dependency setup: the bootstrap
# tools whenever it prepares a Conda channel, a Conda row's lock metapackages (its repository's build and host locks)
# and the wheel lock a wheel row, or a Maven row with a Python, takes as its constraints. Container rows (CI images and
# runner-built images) are keyed without per-row locks; any other family has none and fails.
_ROW_LOCK_SECTIONS = {
    "conda": ("bootstrap_conda", "conda"),
    "wheel": ("wheel",),
    "maven": ("bootstrap_conda", "wheel"),
    "docs": ("bootstrap_conda",),
}
_CONDA_PLATFORMS = {"amd64": "linux-64", "x86_64": "linux-64", "arm64": "linux-aarch64", "aarch64": "linux-aarch64"}
_WHEEL_PLATFORMS = {
    "amd64": "x86_64-manylinux_2_28",
    "x86_64": "x86_64-manylinux_2_28",
    "arm64": "aarch64-manylinux_2_28",
    "aarch64": "aarch64-manylinux_2_28",
}
_CUDA_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)*\Z")


def _lock_records(receipt: dict[str, Any], section: str) -> list[dict[str, Any]]:
    records = receipt.get(section)
    if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
        raise ValueError(f"the locks receipt's {section} must be a list of records")
    for record in records:
        if not isinstance(record.get("path"), str) or not _SHA256.fullmatch(str(record.get("sha256"))):
            raise ValueError(f"a {section} lock record has no path or no sha256")
    return records


def _cuda_scope_matches(scope: Any, requested: str) -> bool:
    """select_conda_lock.py's rule: a lock's CUDA scope matches at the precision it records."""
    if not isinstance(scope, str) or _CUDA_VERSION.fullmatch(scope) is None:
        return False
    scope_parts, requested_parts = scope.split("."), requested.split(".")
    return len(scope_parts) <= len(requested_parts) and scope_parts == requested_parts[: len(scope_parts)]


def _canonical_order(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(records, key=lambda record: json.dumps(record, sort_keys=True))


def row_locks(
    receipt: dict[str, Any],
    *,
    repository: str,
    family: str,
    arch: str,
    cuda_version: str,
    python_version: str,
    reads: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """The records of the train's locks receipt one package row may read, whole and in a canonical order.

    A row's key holds these instead of the whole receipt's digest, so relocking another repository, platform, CUDA
    major or Python, or a wheel lock a Conda row never reads, keeps the row's key (release run 49716246251 rebuilt every
    row after a platform upgrade relocked the train). Each record is kept whole, closure digests included, so any
    change to a lock the row reads changes its key.

    The records are chosen from the row alone (its repository, family, architecture, CUDA version and Python), so the
    reuse plan computes them before the row runs. Dependency setup passes ``reads``, the sections it actually read;
    a section the row's family doesn't cover is an error, never a key that leaves it out.
    """
    sections = _ROW_LOCK_SECTIONS.get(family)
    if sections is None:
        raise ValueError(f"family {family!r} has no per-row locks; only {', '.join(_ROW_LOCK_SECTIONS)} rows do")
    uncovered = sorted(set(reads) - set(sections))
    if uncovered:
        raise ValueError(f"a {family} row reads {', '.join(uncovered)} locks its key would not cover")
    if arch not in _CONDA_PLATFORMS:
        raise ValueError(f"unsupported candidate architecture {arch!r}")
    if not isinstance(cuda_version, str) or _CUDA_VERSION.fullmatch(cuda_version) is None:
        raise ValueError(f"invalid CUDA version {cuda_version!r}")
    if not isinstance(receipt, dict):
        raise ValueError("the locks receipt must be an object")
    locks: dict[str, Any] = {"schema_version": 1, "bootstrap_conda": [], "conda": [], "wheel": []}
    if "bootstrap_conda" in sections:
        bootstrap = _lock_records(receipt, "bootstrap_conda")
        if not bootstrap:
            raise ValueError("the locks receipt has no bootstrap tools for a row that may prepare a Conda channel")
        locks["bootstrap_conda"] = _canonical_order(bootstrap)
    if "conda" in sections:
        name, platform = repository.rsplit("/", 1)[-1], _CONDA_PLATFORMS[arch]
        selected = [
            record
            for record in _lock_records(receipt, "conda")
            if isinstance(record.get("scope"), dict)
            and record["scope"].get("repository") == name
            and record["scope"].get("platform") == platform
            and _cuda_scope_matches(record["scope"].get("cuda"), cuda_version)
        ]
        environments = sorted(str(record["scope"].get("environment")) for record in selected)
        # A repository may also have a run lock, its outputs' runtimes at the train's Python, and a test lock, the
        # environments its recipe tests install (release-scripts #279). The row installs them, so the key holds them
        # and a changed one rebuilds the row.
        if environments not in [["build", "host", *extra] for extra in ([], ["run"], ["test"], ["run", "test"])]:
            raise ValueError(
                f"the locks receipt must hold one build and one host Conda lock, and at most one run and one test "
                f"lock, for {name} ({platform}, CUDA {cuda_version}); found {environments}"
            )
        locks["conda"] = _canonical_order(selected)
    if "wheel" in sections and python_version:
        scope = {"platform": _WHEEL_PLATFORMS[arch], "cuda": cuda_version.split(".", 1)[0], "python": python_version}
        selected = [record for record in _lock_records(receipt, "wheel") if record.get("scope") == scope]
        if len(selected) != 1:
            raise ValueError(f"the locks receipt must hold exactly one wheel lock for {scope}; found {len(selected)}")
        locks["wheel"] = selected
    elif "wheel" in reads:
        raise ValueError(f"a {family} row without a Python reads a wheel lock its key would not cover")
    if family == "wheel" and not python_version:
        raise ValueError("a wheel row needs a Python version to select its wheel lock")
    return locks


# A runner-built rapidsai/docker row's image locks (release-scripts image_lock_plan, lock index schema 7): for its
# architecture, CUDA version and Python, the miniforge, base and notebooks conda environments and the registry and apt
# inputs the images are built from.
IMAGE_LOCK_TARGETS = ("base", "inputs", "miniforge", "notebooks")


def image_locks(receipt: dict[str, Any], *, arch: str, cuda_version: str, python_version: str) -> dict[str, Any]:
    """The image lock records one runner-built docker row is built from, whole and in a canonical order.

    The row's key holds these instead of the receipt's digest: release run 51140599647 rebuilt all four docker rows
    when only the lock index's solve-cache record had changed. Each record is kept whole, closure digests included,
    so any change to a lock the row's images are built from changes its key; locks of other rows never do. The row's
    scope must match exactly one lock of each target: a train without them cannot key the images and fails.
    """
    if arch not in _CONDA_PLATFORMS:
        raise ValueError(f"unsupported candidate architecture {arch!r}")
    if not isinstance(cuda_version, str) or _CUDA_VERSION.fullmatch(cuda_version) is None:
        raise ValueError(f"invalid CUDA version {cuda_version!r}")
    if not python_version:
        raise ValueError("a docker row needs a Python version to select its image locks")
    if not isinstance(receipt, dict) or "image" not in receipt:
        raise ValueError("the locks receipt has no image locks; the train was planned before image locks")
    scope = {"arch": arch, "cuda": cuda_version, "python": python_version}
    selected = [
        record
        for record in _lock_records(receipt, "image")
        if isinstance(record.get("scope"), dict) and {name: record["scope"].get(name) for name in scope} == scope
    ]
    targets = sorted(str(record["scope"].get("target")) for record in selected)
    if targets != list(IMAGE_LOCK_TARGETS):
        raise ValueError(
            f"the locks receipt must hold one image lock of each of {', '.join(IMAGE_LOCK_TARGETS)} for {scope}; "
            f"found {targets}"
        )
    return {"schema_version": 1, "image": _canonical_order(selected)}


_IMAGE_REPOSITORIES = ("ci-conda", "ci-wheel")
_VARIANT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_PINNED_BASE = re.compile(r"docker\.io/[a-z0-9._/-]+:[A-Za-z0-9._-]{1,128}@sha256:[0-9a-f]{64}\Z")
_REFRESH_KEY = re.compile(r"[A-Za-z0-9._-]{0,128}\Z")


def image_key(row: dict[str, Any]) -> str:
    """A candidate image row's key, ``<repository>:<variant>-<arch>``, as in the image map and the train's bases."""
    repository, name, arch = row.get("IMAGE_REPO"), row.get("IMAGE_NAME"), row.get("ARCH")
    if repository not in _IMAGE_REPOSITORIES or arch not in ("amd64", "arm64") or not isinstance(name, str):
        raise ValueError("an image row needs IMAGE_REPO ci-conda or ci-wheel, IMAGE_NAME and ARCH amd64 or arm64")
    variant = name.removeprefix(f"rapidsai/{repository}:")
    if variant == name or _VARIANT.fullmatch(variant) is None:
        raise ValueError(f"image name {name!r} is not rapidsai/{repository}:<variant>")
    return f"{repository}:{variant}-{arch}"


def image_inputs(train: dict[str, Any], row: dict[str, Any]) -> dict[str, Any] | None:
    """What a candidate image row is built from besides ci-imgs, its row and the tooling (plans/per-row-reuse.md, 4a).

    Its base images by digest (the train's ``candidate_image_bases``), the image refresh generation, the build policy
    and the tooling repositories. Not the package locks, variants or sources: the image consumes none of them. None for
    a train that records no base digests: its images build from tags and get no key.
    """
    bases = train.get("candidate_image_bases")
    if bases is None:
        return None
    key = image_key(row)
    entry = bases.get(key) if isinstance(bases, dict) else None
    if not isinstance(entry, dict) or not entry:
        raise ValueError(f"the release train records no base images for {key}")
    for argument, reference in entry.items():
        if not isinstance(argument, str) or not isinstance(reference, str) or not _PINNED_BASE.fullmatch(reference):
            raise ValueError(f"the release train's base image {argument} for {key} is not pinned by digest")
    policy = train.get("candidate_image_policy")
    refresh_key = policy.get("refresh_key", "") if isinstance(policy, dict) else ""
    if policy is not None and (not isinstance(refresh_key, str) or not _REFRESH_KEY.fullmatch(refresh_key)):
        raise ValueError("candidate_image_policy.refresh_key is invalid")
    return {
        "schema_version": 1,
        "base_images": dict(entry),
        "refresh_key": refresh_key,
        "build_policy": _build_policy(train),
        "build_implementation_repositories": _repositories(train),
    }


def image_refresh(train: dict[str, Any]) -> bool:
    """True when the train asks every candidate image to rebuild (``candidate_image_policy.mode: refresh``)."""
    policy = train.get("candidate_image_policy")
    return isinstance(policy, dict) and policy.get("mode") == "refresh"


def upstream_document(selected: list[dict[str, Any]]) -> dict[str, Any]:
    """The upstream packages a row installs, from upstream_selection.py's result, in a canonical order."""
    resolved = {}
    for item in selected:
        source = item.get("source") or {}
        entry = {
            "artifact_key": item["artifact_key"],
            "path": item["path"],
            "release_catalog_key": item.get("release_catalog_key") or "",
            "producer": {
                "repository": source.get("repository") or "",
                "sha": source.get("sha") or "",
                "build_input_digest": item.get("producer_build_input_digest") or "",
            },
            "sha256": item["sha256"],
            "package": item["package"],
        }
        identity = (entry["release_catalog_key"], entry["artifact_key"], entry["path"], entry["sha256"])
        resolved.setdefault(identity, entry)
    return {"schema_version": 1, "dependencies": [resolved[identity] for identity in sorted(resolved)]}


def _write(value: Any) -> None:
    json.dump(value, sys.stdout, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    sys.stdout.write("\n")


def main(argv: list[str] | None = None) -> int:
    """Print the build inputs, their versions, the upstream inputs or an image row's inputs as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build-inputs")
    build.add_argument("--train", required=True, type=Path)
    build.add_argument("--source-inputs", required=True, type=Path)
    version_parser = commands.add_parser("versions", help="Print the versions the build inputs hold.")
    version_parser.add_argument("--train", required=True, type=Path)
    upstream = commands.add_parser("upstream")
    upstream.add_argument("--selected", required=True, type=Path)
    locks = commands.add_parser("row-locks", help="Print the lock records a package row reads.")
    locks.add_argument("--locks", required=True, type=Path, help="The train's locks receipt, already verified.")
    for name in ("repository", "family", "arch", "cuda-version"):
        locks.add_argument(f"--{name}", required=True)
    locks.add_argument("--python-version", default="")
    locks.add_argument(
        "--reads",
        action="append",
        default=[],
        choices=sorted({section for sections in _ROW_LOCK_SECTIONS.values() for section in sections}),
        help="A receipt section the row read; repeat for each.",
    )
    docker = commands.add_parser("image-locks", help="Print the image locks a runner-built docker row is built from.")
    docker.add_argument("--locks", required=True, type=Path, help="The train's locks receipt, already verified.")
    for name in ("arch", "cuda-version", "python-version"):
        docker.add_argument(f"--{name}", required=True)
    image = commands.add_parser("image-inputs", help="Print an image row's inputs, or nothing without base digests.")
    image.add_argument("--train", required=True, type=Path)
    image.add_argument("--image-row", required=True, help="The image matrix row, as JSON.")
    args = parser.parse_args(argv)
    try:
        if args.command == "build-inputs":
            _write(build_inputs(json.loads(args.train.read_text()), json.loads(args.source_inputs.read_text())))
        elif args.command == "row-locks":
            _write(
                row_locks(
                    json.loads(args.locks.read_text()),
                    repository=args.repository,
                    family=args.family,
                    arch=args.arch,
                    cuda_version=args.cuda_version,
                    python_version=args.python_version,
                    reads=args.reads,
                )
            )
        elif args.command == "image-locks":
            _write(
                image_locks(
                    json.loads(args.locks.read_text()),
                    arch=args.arch,
                    cuda_version=args.cuda_version,
                    python_version=args.python_version,
                )
            )
        elif args.command == "versions":
            _write(versions(json.loads(args.train.read_text())))
        elif args.command == "image-inputs":
            row = json.loads(args.image_row)
            if not isinstance(row, dict):
                raise ValueError("the image row must be a JSON object")
            found = image_inputs(json.loads(args.train.read_text()), row)
            if found is not None:
                _write(found)
        else:
            _write(upstream_document(json.loads(args.selected.read_text())))
    except ValueError as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    sys.exit(main())
