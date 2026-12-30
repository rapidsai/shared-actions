#!/usr/bin/env python3
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""Bind a patch train's unpatched repositories to the artifacts its base train released, for the reuse plan.

A patch train (rapidsai/release-scripts patch_train.py) names the promoted train it patches, the repositories it
patches, and every file (by SHA-256) it carries from the base for the other units. Those repositories must not be
rebuilt, and looking their rows up by reuse key would not find them: a key holds the train's whole version map, which
a patch changes. So the whole repository is bound here at once, from the base's own references:

1. The base's completed runs are tried newest first, and the first one whose catalogs hold exactly the approved files
   is taken. The base may have completed another run after it was approved.
2. Every payload of every one of its artifacts must still have the checksum its artifact index names.
3. Only then are the references copied into this train and bound to this run, as a reused row's are (row_reuse.py), so
   setup and collection accept them by the rules they already have.

An approved file that no run has, a file nobody approved or a changed object is an error. The repository is never
rebuilt instead: that would publish different bytes under a version users already have.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from row_reuse import HEX64, SAFE, Miss, _completed, _json, _unchanged, _verified, bind_reuse

_COMPLETION = re.compile(r"([0-9]+)\.([0-9]+)\.json\Z")
_REFERENCE_NAME = re.compile(r"bundle-reference\.([A-Za-z0-9_-]+)\.json\Z")
_ARTIFACT_KEY = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*/[0-9a-f]{64}\Z")


class CarryError(Exception):
    """The base train's artifacts cannot stand in for the unpatched repositories; the run must stop."""


@dataclass(frozen=True)
class CarriedArtifact:
    """One artifact of the base, bound to this run."""

    repository: str
    reference: dict[str, Any]
    catalog: dict[str, Any]

    @property
    def units(self) -> set[str]:
        return {entry["release_catalog_key"] for entry in self.catalog["entries"]}


@dataclass(frozen=True)
class Carried:
    """What a patch train carries from its base."""

    run: str
    attempt: str
    # Bare names, as in the train's source_revisions.
    repositories: frozenset[str]
    artifacts: tuple[CarriedArtifact, ...]

    def of_unit(self, unit: str) -> list[dict[str, Any]]:
        return [artifact.reference for artifact in self.artifacts if unit in artifact.units]


def carried_files(train: dict[str, Any]) -> dict[str, dict[str, dict[str, str]]]:
    """Repository -> unit -> file name -> sha256 of everything the patch train carries, checked for shape."""
    patch = train.get("patch")
    files = patch.get("carried_artifacts") if isinstance(patch, dict) else None
    if (
        not isinstance(patch, dict)
        or not HEX64.fullmatch(str(patch.get("base_train_sha256")))
        or not isinstance(patch.get("repositories"), dict)
        or not patch["repositories"]
        or not isinstance(files, dict)
        or not all(
            isinstance(unit, dict) and unit and all(HEX64.fullmatch(str(digest)) for digest in unit.values())
            for unit in files.values()
        )
    ):
        raise CarryError("the patch train does not say what it patches and which files it carries")
    carried: dict[str, dict[str, dict[str, str]]] = {}
    expected = set()
    for unit in train["release_units"]:
        if unit.get("artifact_family") == "source" or unit.get("repository") in patch["repositories"]:
            continue
        repository = unit.get("repository")
        if not isinstance(repository, str) or not SAFE.fullmatch(repository):
            raise CarryError(f"{unit['id']} names no safe repository")
        expected.add(unit["id"])
        if unit["id"] in files:
            carried.setdefault(repository, {})[unit["id"]] = files[unit["id"]]
    if expected != set(files):
        wrong = ", ".join(sorted(expected ^ set(files)))
        raise CarryError(f"the patch train must list carried files for exactly its unpatched units; wrong for {wrong}")
    return carried


def carry_base(
    s3: Any,
    train: dict[str, Any],
    base: dict[str, Any],
    *,
    train_sha256: str,
    run_id: str,
    run_attempt: str,
    train_prefix: str,
    workers: int,
) -> Carried:
    """Check and bind every artifact of the unpatched repositories. Nothing is written unless all of them are good."""
    files = carried_files(train)
    base_sha256 = train["patch"]["base_train_sha256"]
    for repository in files:
        for field in ("source_revisions", "github_repositories"):
            if train[field].get(repository) != base[field].get(repository) or repository not in train[field]:
                raise CarryError(f"{repository} is not patched, but its {field} entry is not the base train's")
    root = f"{train_prefix}/{base_sha256}/"
    with ThreadPoolExecutor(max_workers=workers) as pool:
        listings = dict(zip(files, pool.map(lambda name: s3.keys(f"{root}{name}/"), files), strict=True))
        reasons = []
        for run, attempt in _completed_runs(s3, train_prefix, base_sha256):
            try:
                found = _run_artifacts(s3, train, listings, root, base_sha256, run, attempt, pool)
                _check_files(files, found)
            except Miss as miss:
                reasons.append(f"run {run}.{attempt}: {miss}")
                continue
            break
        else:
            raise CarryError(
                f"no completed run of the base train {base_sha256} has the files this patch carries: "
                + ("; ".join(reasons) or "it completed no run")
            )
        try:
            copies = list(pool.map(lambda item: _copy(s3, item, train_prefix, train_sha256, base_sha256), found))
        except Miss as miss:
            raise CarryError(f"the base train's artifacts changed since they were released: {miss}") from miss
        chosen: dict[tuple[str, str, str], dict[str, Any]] = {}
        for artifact in copies:
            reference = artifact.reference
            source = (reference["repository"], reference["source_run_id"], reference["source_run_attempt"])
            chosen.setdefault(source, {})[reference["source_artifact"]] = reference

        def bind(item: tuple[tuple[str, str, str], dict[str, Any]]) -> None:
            (repository, source_run, source_attempt), references = item
            args = argparse.Namespace(
                repository=repository,
                train_sha256=train_sha256,
                train_prefix=train_prefix,
                run_id=run_id,
                run_attempt=run_attempt,
            )
            bind_reuse(s3, args, (source_run, source_attempt, references))

        list(pool.map(bind, sorted(chosen.items(), key=lambda item: item[0])))
    return Carried(run, attempt, frozenset(files), tuple(copies))


def _completed_runs(s3: Any, train_prefix: str, train: str) -> Iterable[tuple[str, str]]:
    """The base's completed runs, newest first, each at its last completed attempt."""
    prefix = f"{train_prefix}/{train}/completions/"
    attempts: dict[int, int] = {}
    for key in s3.keys(prefix):
        match = _COMPLETION.fullmatch(key.removeprefix(prefix))
        if match is not None:
            attempts[int(match[1])] = max(int(match[2]), attempts.get(int(match[1]), 0))
    for run, attempt in sorted(attempts.items(), reverse=True):
        if _completed(s3, train_prefix, train, str(run), str(attempt)):
            yield str(run), str(attempt)


def _run_artifacts(
    s3: Any,
    train: dict[str, Any],
    listings: dict[str, list[str]],
    root: str,
    base_sha256: str,
    run: str,
    attempt: str,
    pool: ThreadPoolExecutor,
) -> list[CarriedArtifact]:
    """Every artifact of these repositories that one run of the base built, in its newest attempt, or reused."""
    wanted: list[tuple[str, str, str]] = []
    for repository, keys in listings.items():
        built: dict[str, tuple[int, str]] = {}
        bound: dict[str, str] = {}
        for key in keys:
            parts = key.removeprefix(f"{root}{repository}/").split("/")
            if len(parts) != 3:
                continue
            if parts[0] == "reuse-bindings":
                if parts[1] == run and parts[2].endswith(".json"):
                    bound[parts[2].removesuffix(".json")] = key
                continue
            name = _REFERENCE_NAME.fullmatch(parts[2])
            built_run, _, built_attempt = parts[0].partition(".")
            if name is None or built_run != run or not built_attempt.isdigit() or int(built_attempt) > int(attempt):
                continue
            if int(built_attempt) > built.get(name[1], (0, ""))[0]:
                built[name[1]] = (int(built_attempt), key)
        if both := sorted(set(built) & set(bound)):
            raise Miss(f"{repository} both built and reused {', '.join(both)}")
        wanted += [(repository, artifact, key) for artifact, (_, key) in built.items()]
        wanted += [(repository, artifact, key) for artifact, key in bound.items()]

    def load(item: tuple[str, str, str]) -> CarriedArtifact:
        repository, artifact, key = item
        if "/reuse-bindings/" in key:
            binding = _json(s3, key)
            fields = ("source_run_id", "source_run_attempt", "build_input_digest")
            if not isinstance(binding, dict) or not all(isinstance(binding.get(field), str) for field in fields):
                raise Miss(f"{key} is not a reuse binding")
            source_run, source_attempt, digest = (binding[field] for field in fields)
            key = f"{root}{repository}/{source_run}.{source_attempt}/{digest}/bundle-reference.{artifact}.json"
        reference = _json(s3, key)
        _check_reference(reference, key, train["github_repositories"][repository], artifact, base_sha256)
        catalog = _json(s3, reference["bundle_key"])
        source = catalog.get("source") if isinstance(catalog, dict) else None
        if (
            not isinstance(source, dict)
            or source.get("repository") != train["github_repositories"][repository]
            or source.get("sha") != train["source_revisions"][repository]
            or not isinstance(catalog.get("entries"), list)
            or not all(
                isinstance(entry, dict)
                and all(isinstance(entry.get(field), str) for field in ("release_catalog_key", "path", "sha256"))
                for entry in catalog["entries"]
            )
        ):
            raise Miss(f"the catalog of {artifact} is not one of {repository} at the commit the train froze")
        return CarriedArtifact(repository, reference, catalog)

    return list(pool.map(load, sorted(wanted)))


def _check_reference(reference: Any, key: str, repository: str, artifact: str, base_sha256: str) -> None:
    run_attempt, digest = key.split("/")[-3:-1]
    if (
        not isinstance(reference, dict)
        or reference.get("schema_version") != 4
        or reference.get("storage_layout") != 2
        or reference.get("train_sha256") != base_sha256
        or reference.get("repository") != repository
        or reference.get("source_artifact") != artifact
        or f"{reference.get('source_run_id')}.{reference.get('source_run_attempt')}" != run_attempt
        or reference.get("build_input_digest") != digest
        or not HEX64.fullmatch(digest)
        or not _ARTIFACT_KEY.fullmatch(str(reference.get("artifact_key")))
        or reference.get("artifact_index_key") != f"{reference['artifact_key']}/artifact-index.json"
        or not isinstance(reference.get("bundle_key"), str)
    ):
        raise Miss(f"{key} is not the base train's reference for {artifact}")


def _check_files(files: dict[str, dict[str, dict[str, str]]], artifacts: list[CarriedArtifact]) -> None:
    """The run's catalogs must hold every approved file, and no file name the base did not release.

    Two rows may build one file name with different bytes (a noarch package, for one). Collection keeps one copy, the
    same one for the same rows, so only that copy's digest was approved; the others are carried with their rows.
    """
    present: dict[tuple[str, str], set[str]] = {}
    for artifact in artifacts:
        for entry in artifact.catalog["entries"]:
            unit, path = entry["release_catalog_key"], entry["path"]
            if path not in files[artifact.repository].get(unit, {}):
                raise Miss(f"{unit} {path} is not a file the base released")
            present.setdefault((unit, path), set()).add(entry["sha256"])
    for units in files.values():
        for unit, approved in units.items():
            for path, digest in approved.items():
                if digest not in present.get((unit, path), set()):
                    raise Miss(f"{unit} {path} with sha256 {digest} is missing")


def _copy(
    s3: Any, artifact: CarriedArtifact, train_prefix: str, train_sha256: str, base_sha256: str
) -> CarriedArtifact:
    """The artifact's reference for this train, after checking everything it names, or raise Miss."""
    reference = artifact.reference
    name = reference["source_artifact"]
    earlier = reference.get("reuse")
    # The base may have reused it from an even earlier train, whose run is the one with the completion record.
    source_train = earlier.get("source_train_sha256") if isinstance(earlier, dict) else base_sha256
    run, attempt = reference["source_run_id"], reference["source_run_attempt"]
    if not HEX64.fullmatch(str(source_train)) or not (
        _completed(s3, train_prefix, source_train, run, attempt) or _verified(s3, train_prefix, source_train, reference)
    ):
        raise Miss(f"run {run}.{attempt} has no completion record, and verify recorded no check of {name}")
    index = _json(s3, reference["artifact_index_key"])
    entries = index.get("entries") if isinstance(index, dict) else None
    if (
        not isinstance(entries, list)
        or not entries
        or index.get("build_input_digest") != reference["build_input_digest"]
    ):
        raise Miss(f"the artifact index of {name} is not this build's")
    objects = {}
    indexed = {}
    for entry in entries:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str) or path.startswith("/") or ".." in path.split("/"):
            raise Miss(f"the artifact index of {name} has an unsafe path")
        key = f"{reference['artifact_key']}/{path}"
        head = _unchanged(s3, key, str(entry.get("sha256")))
        if not head.get("VersionId"):
            raise Miss(f"{key} has no object version")
        indexed[path] = entry["sha256"]
        objects[key] = {"version_id": head["VersionId"], "sha256": entry["sha256"], "size": int(head["ContentLength"])}
    for entry in artifact.catalog["entries"]:
        if indexed.get(entry["path"]) != entry["sha256"]:
            raise Miss(f"the catalog and the artifact index of {name} disagree on {entry['path']}")
    if isinstance(earlier, dict) and earlier.get("artifact_objects") != objects:
        raise Miss(f"the objects of {name} are not the ones the base train recorded")
    copied = {
        **reference,
        "train_sha256": train_sha256,
        "reuse": {"source_train_sha256": source_train, "artifact_objects": objects},
    }
    return CarriedArtifact(artifact.repository, copied, artifact.catalog)


def carried_image(carried: Carried, row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The one artifact of the base that holds a CI image row's image, as ``{artifact: reference}``."""
    repository, _, tag = row["IMAGE_NAME"].partition(":")
    identity = (f"docker.io/{repository}", f"{tag}-{row['ARCH']}")
    package: Callable[[dict[str, Any]], tuple[Any, Any]] = lambda entry: (  # noqa: E731
        (entry.get("package") or {}).get("name"),
        (entry.get("package") or {}).get("build"),
    )
    found = {
        artifact.reference["source_artifact"]: artifact.reference
        for artifact in carried.artifacts
        if any(package(entry) == identity for entry in artifact.catalog["entries"])
    }
    if len(found) != 1:
        raise CarryError(f"the base train has {len(found)} images {':'.join(identity)}, not one")
    return found
