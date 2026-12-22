# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Package one release row's Maven build into the archive and identity the release catalog records.

A Maven release unit is cataloged as a Maven-repository-layout ``.tar.gz`` per build row: ``<group path>/<artifact>/
<version>/<artifact>-<version>.{jar,pom}`` and any classifier, sources or javadoc JARs beside them. release-scripts
checks that layout before it admits the archive, and dependency setup unpacks it into a downstream row's local Maven
repository. Projects' own CI scripts leave their Maven output in different places, so the release file says where:

``directory``
    The files a build left in one directory (``*`` may name a single directory the row created, such as cudf's
    ``output_jars/<classifier>``): every ``<artifact>-<version>.jar`` and ``<artifact>-<version>-*.jar`` except test
    JARs, and the POM named by ``pom``. With ``"primary": "classifier"`` the build has no unclassified JAR, and the
    row's single classifier JAR is also the primary one, as cudf's own Maven assembly does.
``local-repository``
    Every artifact of one group that the build installed into the row's local Maven repository (cuvs-lucene's
    modules). An artifact whose POM declares a packaging other than ``pom`` must have its JAR.

Every file must carry the train's frozen version: a build that produced another version (a ``-SNAPSHOT``) fails here
rather than in the catalog. The archive lists members explicitly, sorted, with fixed owners and times.

Maven Central refuses a deployment in which a published file has no ``.md5`` or ``.sha1`` beside it, and nothing after
the build may add files to the approved bytes except the signing job's ``.asc``. So the archive carries both for every
published file, computed here from the bytes it packs; checksum files the build left are dropped, never trusted.
"""

from __future__ import annotations

import argparse
import glob
import gzip
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import xml.etree.ElementTree as ElementTree  # nosec B405 - parses POMs the row's own build just wrote
from pathlib import Path

_COORDINATE = re.compile(r"^(?P<group>[A-Za-z0-9_.-]+):(?P<artifact>[A-Za-z0-9_.-]+)$")
_GROUP = re.compile(r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$")
_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_ARCHES = frozenset({"amd64", "arm64"})
_CUDA = re.compile(r"^(?P<major>[0-9]+)(\.[0-9]+)*$")
# Files Maven writes into a local repository about its own bookkeeping, never published.
_LOCAL_REPOSITORY_BOOKKEEPING = frozenset(
    {"_remote.repositories", "maven-metadata-local.xml", "resolver-status.properties"}
)
# Maven Central requires these two beside every published file; a signature needs none.
_CHECKSUMS = ("md5", "sha1")
_CHECKSUM_SUFFIXES = (".md5", ".sha1", ".sha256", ".sha512")
_SIGNATURE_SUFFIX = ".asc"
_POM_NAMESPACE = re.compile(r"^\{[^}]*\}")


class PackageError(ValueError):
    """The row's Maven output cannot be cataloged as declared."""


def _pom_field(pom: Path, field: str) -> str | None:
    try:
        root = ElementTree.parse(pom).getroot()  # noqa: S314 # nosec B314 - a POM the row's own build wrote
    except (ElementTree.ParseError, OSError) as error:
        raise PackageError(f"{pom.name} is not a readable POM: {error}") from error
    for child in root:
        if _POM_NAMESPACE.sub("", child.tag) == field:
            return (child.text or "").strip()
    return None


def _pom_version(pom: Path) -> str:
    version = _pom_field(pom, "version")
    if version is None:
        try:
            root = ElementTree.parse(pom).getroot()  # noqa: S314 # nosec B314 - a POM the row's own build wrote
        except ElementTree.ParseError as error:
            raise PackageError(f"{pom.name} is not a readable POM: {error}") from error
        for child in root:
            if _POM_NAMESPACE.sub("", child.tag) == "parent":
                version = next(
                    ((item.text or "").strip() for item in child if _POM_NAMESPACE.sub("", item.tag) == "version"),
                    None,
                )
    if not version:
        raise PackageError(f"{pom.name} declares no version")
    return version


def _single_directory(pattern: str, root: Path) -> Path:
    if os.path.isabs(pattern) or ".." in Path(pattern).parts:
        raise PackageError(f"directory {pattern!r} must be relative to the checkout")
    matches = sorted(Path(match) for match in glob.glob(str(root / pattern)) if Path(match).is_dir())
    if len(matches) != 1:
        raise PackageError(f"directory {pattern!r} must match exactly one directory, found {len(matches)}")
    return matches[0]


def _from_directory(spec: dict, version: str, root: Path) -> tuple[str, dict[str, Path]]:
    match = _COORDINATE.fullmatch(str(spec.get("coordinate", "")))
    if match is None:
        raise PackageError("a directory package needs coordinate group:artifact")
    group, artifact = match["group"], match["artifact"]
    directory = _single_directory(str(spec.get("directory", "")), root)
    stem = f"{artifact}-{version}"
    jars = sorted(path for path in directory.glob(f"{artifact}-*.jar") if path.is_file())
    # A -SNAPSHOT build of the same base version would otherwise look like a classifier JAR.
    other = [
        path.name
        for path in jars
        if not (path.name == f"{stem}.jar" or path.name.startswith(f"{stem}-")) or "SNAPSHOT" in path.name
    ]
    if other:
        raise PackageError(f"{directory.name} holds {', '.join(other)}, not version {version} the train expects")
    kept = [path for path in jars if not path.name.endswith("-tests.jar")]
    files = {path.name: path for path in kept}
    primary = spec.get("primary", "plain")
    if primary == "classifier":
        if f"{stem}.jar" in files:
            raise PackageError(f"{directory.name} already has {stem}.jar; the primary JAR is not a classifier's")
        classified = [name for name in files if not name.endswith(("-sources.jar", "-javadoc.jar"))]
        if len(classified) != 1:
            raise PackageError(f"{directory.name} must hold exactly one classifier JAR, found {sorted(classified)}")
        files[f"{stem}.jar"] = files[classified[0]]
    elif primary != "plain":
        raise PackageError(f"primary must be plain or classifier, not {primary!r}")
    if f"{stem}.jar" not in files:
        raise PackageError(f"{directory.name} has no {stem}.jar")
    pom_name = str(spec.get("pom", "")).replace("{version}", version)
    pom = directory / pom_name
    if not pom_name or "/" in pom_name or not pom.is_file():
        raise PackageError(f"{directory.name} has no POM {pom_name!r}")
    if _pom_version(pom) != version:
        raise PackageError(f"{pom_name} declares version {_pom_version(pom)}, not {version} the train expects")
    files[f"{stem}.pom"] = pom
    prefix = f"{group.replace('.', '/')}/{artifact}/{version}"
    return f"{group}:{artifact}", {f"{prefix}/{name}": path for name, path in files.items()}


def _from_local_repository(spec: dict, version: str, repository: Path | None) -> tuple[str, dict[str, Path]]:
    group, identity = str(spec.get("group", "")), str(spec.get("identity", ""))
    if _GROUP.fullmatch(group) is None or not re.fullmatch(r"[A-Za-z0-9_.-]+", identity):
        raise PackageError("a local-repository package needs a group and an identity artifact")
    if repository is None:
        raise PackageError("a local-repository package needs the row's local Maven repository")
    group_directory = repository / group.replace(".", "/")
    artifacts = sorted(path for path in group_directory.iterdir() if path.is_dir()) if group_directory.is_dir() else []
    files: dict[str, Path] = {}
    for artifact_directory in artifacts:
        artifact = artifact_directory.name
        versions = sorted(path.name for path in artifact_directory.iterdir() if path.is_dir())
        if versions != [version]:
            raise PackageError(
                f"{group}:{artifact} was installed as {versions}, not version {version} the train expects"
            )
        version_directory = artifact_directory / version
        stem = f"{artifact}-{version}"
        pom = version_directory / f"{stem}.pom"
        if not pom.is_file():
            raise PackageError(f"{group}:{artifact} has no {stem}.pom")
        packaging = _pom_field(pom, "packaging") or "jar"
        if packaging != "pom" and not (version_directory / f"{stem}.jar").is_file():
            raise PackageError(f"{group}:{artifact} is packaged as {packaging} but has no {stem}.jar")
        for path in sorted(version_directory.iterdir()):
            if path.name in _LOCAL_REPOSITORY_BOOKKEEPING or path.name.endswith((".lastUpdated", *_CHECKSUM_SUFFIXES)):
                continue
            if not path.is_file() or path.is_symlink():
                raise PackageError(f"{group}:{artifact} holds {path.name}, which is not a regular file")
            if not path.name.startswith(stem):
                raise PackageError(f"{group}:{artifact} holds {path.name}, not version {version} the train expects")
            files[f"{group.replace('.', '/')}/{artifact}/{version}/{path.name}"] = path
    if identity not in {path.name for path in artifacts}:
        raise PackageError(f"the build installed no {group}:{identity}")
    return f"{group}:{identity}", files


def _with_checksums(files: dict[str, Path]) -> dict[str, bytes]:
    """Every file's bytes, plus a ``.md5`` and ``.sha1`` (the bare hex digest) for each that is not a signature."""
    contents: dict[str, bytes] = {}
    for name, path in files.items():
        data = path.read_bytes()
        contents[name] = data
        if not name.endswith(_SIGNATURE_SUFFIX):
            for algorithm in _CHECKSUMS:
                # Transfer checksums Central's layout asks for, not a security control.
                digest = hashlib.new(algorithm, data, usedforsecurity=False).hexdigest()
                contents[f"{name}.{algorithm}"] = digest.encode()
    return contents


def _write_archive(archive: Path, contents: dict[str, bytes]) -> None:
    directories = sorted(
        {str(Path(name).parents[index]) for name in contents for index in range(len(Path(name).parts) - 1)}
    )
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as bundle:
        for name in directories:
            member = tarfile.TarInfo(name)
            member.type, member.mode, member.mtime = tarfile.DIRTYPE, 0o755, 0
            bundle.addfile(member)
        for name in sorted(contents):
            data = contents[name]
            member = tarfile.TarInfo(name)
            member.size, member.mode, member.mtime = len(data), 0o644, 0
            bundle.addfile(member, io.BytesIO(data))
    with archive.open("xb") as output, gzip.GzipFile(fileobj=output, mode="wb", mtime=0, filename="") as compressed:
        compressed.write(buffer.getvalue())


def package(
    spec: dict,
    *,
    version: str,
    arch: str,
    cuda_version: str,
    artifact_name: str,
    output_directory: Path,
    root: Path,
    local_repository: Path | None,
) -> dict:
    """Write ``<artifact_name>.tar.gz`` and its identity file; return the release-catalog configuration."""
    if _VERSION.fullmatch(version) is None:
        raise PackageError(f"the train's Maven version must be MAJOR.MINOR.PATCH, not {version!r}")
    if arch not in _ARCHES:
        raise PackageError(f"arch must be amd64 or arm64, not {arch!r}")
    cuda = _CUDA.fullmatch(cuda_version)
    if cuda is None:
        raise PackageError(f"CUDA version must be numeric, not {cuda_version!r}")
    if _NAME.fullmatch(artifact_name) is None:
        raise PackageError(f"artifact name must match [A-Za-z0-9_-]+, not {artifact_name!r}")
    unit = str(spec.get("unit", ""))
    if re.fullmatch(r"maven:[A-Za-z0-9_.-]+", unit) is None:
        raise PackageError(f"unit must be a maven: release unit, not {unit!r}")
    source = spec.get("source")
    if source == "directory":
        name, files = _from_directory(spec, version, root)
    elif source == "local-repository":
        name, files = _from_local_repository(spec, version, local_repository)
    else:
        raise PackageError(f"source must be directory or local-repository, not {source!r}")
    output_directory.mkdir(parents=True, exist_ok=True)
    archive = output_directory / f"{artifact_name}.tar.gz"
    identity_file = output_directory / f"{artifact_name}.identity.json"
    _write_archive(archive, _with_checksums(files))
    identity = {
        "ecosystem": "maven",
        "name": name,
        "version": version,
        # Dependency setup selects a Maven package for a downstream row by <amd64|arm64>-cuda<major>.
        "platform": f"{arch}-cuda{cuda['major']}",
        "cuda_major": cuda["major"],
    }
    identity_file.write_text(json.dumps(identity, indent=2, sort_keys=True) + "\n")
    return {
        "release_catalog_key": unit,
        "artifact_directory": str(output_directory),
        "artifacts": [{"path": archive.name, "package_identity_file": identity_file.name}],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--spec", required=True, help="JSON packaging declaration from the release file")
    parser.add_argument("--version", required=True)
    parser.add_argument("--arch", required=True)
    parser.add_argument("--cuda-version", required=True)
    parser.add_argument("--artifact-name", required=True)
    parser.add_argument("--output-directory", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--local-repository", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        spec = json.loads(args.spec)
        if not isinstance(spec, dict):
            raise PackageError("the packaging declaration must be a JSON object")
        config = package(
            spec,
            version=args.version,
            arch=args.arch,
            cuda_version=args.cuda_version,
            artifact_name=args.artifact_name,
            output_directory=args.output_directory,
            root=args.root,
            local_repository=args.local_repository,
        )
    except (PackageError, json.JSONDecodeError, FileExistsError) as error:
        print(f"cannot package the Maven build: {error}", file=sys.stderr)
        return 1
    print(json.dumps(config, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
