# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Packaging a Maven release row for the catalog, and serving declared same-run Maven downloads.

cudf and cuvs release/26.12 leave their Maven builds in three shapes (cudf ``output_jars/<classifier>``, cuvs-java
``java/cuvs-java/target``, cuvs-lucene's modules installed into the local Maven repository), and none of their scripts
writes the catalog archive the release file needs. cuvs ci/build_lucene.sh downloads cuvs-java by a GitHub artifact
name that no release row can publish.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "release-candidate-maven"))
sys.path.insert(0, str(ROOT / "release-candidate-dependencies"))

import install_download_shim  # noqa: E402
import package_maven  # noqa: E402
from extract_maven_repository import extract_repository  # noqa: E402

VERSION = "26.12.0"


def pom(group: str, artifact: str, version: str = VERSION, packaging: str | None = None) -> str:
    packaged = f"<packaging>{packaging}</packaging>" if packaging else ""
    return (
        '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
        f"<groupId>{group}</groupId><artifactId>{artifact}</artifactId><version>{version}</version>{packaged}</project>"
    )


def run(spec, tmp_path, *, name="cuvs-java-amd64-cuda12", repository=None, arch="amd64", cuda="12.9.2"):
    return package_maven.package(
        spec,
        version=VERSION,
        arch=arch,
        cuda_version=cuda,
        artifact_name=name,
        output_directory=tmp_path / "out",
        root=tmp_path,
        local_repository=repository,
    )


def members(archive: Path) -> list[str]:
    with tarfile.open(archive) as bundle:
        return [member.name for member in bundle.getmembers() if member.isfile()]


def contents(archive: Path) -> dict[str, bytes]:
    with tarfile.open(archive) as bundle:
        return {member.name: bundle.extractfile(member).read() for member in bundle.getmembers() if member.isfile()}


def with_checksums(*published: str) -> list[str]:
    """The members an archive of these published files holds: each one with its .md5 and .sha1, in archive order."""
    return sorted(f"{name}{suffix}" for name in published for suffix in ("", ".md5", ".sha1"))


def assert_checksums_match(archive: Path) -> None:
    files = contents(archive)
    published = [name for name in files if not name.endswith((".md5", ".sha1"))]
    assert published
    for name in published:
        assert files[f"{name}.md5"].decode() == hashlib.md5(files[name], usedforsecurity=False).hexdigest()
        assert files[f"{name}.sha1"].decode() == hashlib.sha1(files[name], usedforsecurity=False).hexdigest()


CUVS_JAVA = {
    "unit": "maven:cuvs-java",
    "source": "directory",
    "directory": "java/cuvs-java/target",
    "coordinate": "com.nvidia.cuvs:cuvs-java",
    "pom": "pom.xml",
}


def cuvs_java_target(tmp_path: Path, version: str = VERSION) -> Path:
    target = tmp_path / "java/cuvs-java/target"
    target.mkdir(parents=True)
    for name in (
        f"cuvs-java-{version}.jar",
        f"cuvs-java-{version}-x86_64-cuda12.jar",
        f"cuvs-java-{version}-tests.jar",
    ):
        (target / name).write_bytes(name.encode())
    (target / "pom.xml").write_text(pom("com.nvidia.cuvs", "cuvs-java", version))
    return target


def test_cuvs_java_target_becomes_a_repository_archive_with_its_identity(tmp_path):
    cuvs_java_target(tmp_path)
    config = run(CUVS_JAVA, tmp_path)
    assert config == {
        "release_catalog_key": "maven:cuvs-java",
        "artifact_directory": str(tmp_path / "out"),
        "artifacts": [
            {"path": "cuvs-java-amd64-cuda12.tar.gz", "package_identity_file": "cuvs-java-amd64-cuda12.identity.json"}
        ],
    }
    stem = "com/nvidia/cuvs/cuvs-java/26.12.0/cuvs-java-26.12.0"
    archive = tmp_path / "out/cuvs-java-amd64-cuda12.tar.gz"
    assert members(archive) == with_checksums(f"{stem}-x86_64-cuda12.jar", f"{stem}.jar", f"{stem}.pom")
    assert_checksums_match(archive)
    identity = json.loads((tmp_path / "out/cuvs-java-amd64-cuda12.identity.json").read_text())
    # amd64, never RAPIDS_CONDA_ARCH's linux64: dependency setup selects by <amd64|arm64>-cuda<major>.
    assert identity == {
        "ecosystem": "maven",
        "name": "com.nvidia.cuvs:cuvs-java",
        "version": VERSION,
        "platform": "amd64-cuda12",
        "cuda_major": "12",
    }


def test_the_archive_has_no_root_member_and_unpacks_into_a_downstream_repository(tmp_path):
    cuvs_java_target(tmp_path)
    run(CUVS_JAVA, tmp_path)
    archive = tmp_path / "out/cuvs-java-amd64-cuda12.tar.gz"
    with tarfile.open(archive) as bundle:
        names = [member.name for member in bundle.getmembers()]
        assert all(member.mtime == 0 and member.uid == 0 for member in bundle.getmembers())
    # extract_maven_repository.py refuses a "." member, which tar -C dir . would write.
    assert names[0] == "com" and not any(name in {".", "./"} or name.startswith("./") for name in names)
    extract_repository(archive, tmp_path / "repository")
    assert (tmp_path / "repository/com/nvidia/cuvs/cuvs-java/26.12.0/cuvs-java-26.12.0.pom").is_file()


def test_packaging_is_byte_for_byte_reproducible(tmp_path):
    cuvs_java_target(tmp_path)
    run(CUVS_JAVA, tmp_path, name="first")
    run(CUVS_JAVA, tmp_path, name="second")
    assert (tmp_path / "out/first.tar.gz").read_bytes() == (tmp_path / "out/second.tar.gz").read_bytes()


def test_a_snapshot_build_fails_instead_of_reaching_the_catalog(tmp_path):
    cuvs_java_target(tmp_path, version="26.12.0-SNAPSHOT")
    with pytest.raises(package_maven.PackageError, match=r"not version 26\.12\.0 the train expects"):
        run(CUVS_JAVA, tmp_path)
    assert not (tmp_path / "out").exists() or not list((tmp_path / "out").iterdir())


CUDF_JAVA = {
    "unit": "maven:cudf-java",
    "source": "directory",
    "directory": "output_jars/*",
    "coordinate": "ai.rapids:cudf",
    "pom": "cudf-{version}.pom",
    "primary": "classifier",
}


def cudf_classifier(tmp_path: Path, classifier: str = "cuda13-arm64", version: str = VERSION) -> None:
    directory = tmp_path / "output_jars" / classifier
    directory.mkdir(parents=True)
    for name in (f"cudf-{version}-{classifier}.jar", f"cudf-{version}-sources.jar", f"cudf-{version}-javadoc.jar"):
        (directory / name).write_bytes(name.encode())
    (directory / f"cudf-{version}.pom").write_text(pom("ai.rapids", "cudf", version))


def test_a_cudf_classifier_row_carries_its_classifier_jar_as_the_primary_one(tmp_path):
    # cudf's java/ci/assemble_maven_repo.sh also copies a classifier JAR as the unclassified primary JAR.
    cudf_classifier(tmp_path)
    run(CUDF_JAVA, tmp_path, name="cudf-java-arm64-cuda13", arch="arm64", cuda="13.4.3")
    stem = "ai/rapids/cudf/26.12.0/cudf-26.12.0"
    archive = tmp_path / "out/cudf-java-arm64-cuda13.tar.gz"
    assert members(archive) == with_checksums(
        f"{stem}-cuda13-arm64.jar",
        f"{stem}-javadoc.jar",
        f"{stem}-sources.jar",
        f"{stem}.jar",
        f"{stem}.pom",
    )
    assert_checksums_match(archive)
    with tarfile.open(archive) as bundle:
        primary = bundle.extractfile(f"{stem}.jar").read()
    assert primary == b"cudf-26.12.0-cuda13-arm64.jar"


def test_a_cudf_row_needs_exactly_one_classifier_directory(tmp_path):
    cudf_classifier(tmp_path)
    cudf_classifier(tmp_path, classifier="cuda12")
    with pytest.raises(package_maven.PackageError, match="exactly one directory, found 2"):
        run(CUDF_JAVA, tmp_path)


CUVS_LUCENE = {
    "unit": "maven:cuvs-lucene",
    "source": "local-repository",
    "group": "com.nvidia.cuvs.lucene",
    "identity": "cuvs-lucene",
}


def install(repository: Path, group: str, artifact: str, packaging: str | None, *, jar: bool) -> Path:
    directory = repository / group.replace(".", "/") / artifact / VERSION
    directory.mkdir(parents=True)
    (directory / f"{artifact}-{VERSION}.pom").write_text(pom(group, artifact, packaging=packaging))
    if jar:
        (directory / f"{artifact}-{VERSION}.jar").write_bytes(artifact.encode())
    (directory / "_remote.repositories").write_text("bookkeeping")
    return directory


def lucene_repository(tmp_path: Path) -> Path:
    repository = tmp_path / "m2"
    install(repository, "com.nvidia.cuvs.lucene", "cuvs-lucene-parent", "pom", jar=False)
    install(repository, "com.nvidia.cuvs.lucene", "cuvs-lucene", "pom", jar=False)
    for minor in ("10.2", "10.6"):
        install(repository, "com.nvidia.cuvs.lucene", f"cuvs-lucene-{minor}", None, jar=True)
    # The upstream unit dependency setup unpacked is not cuvs-lucene's to publish.
    install(repository, "com.nvidia.cuvs", "cuvs-java", None, jar=True)
    return repository


def test_cuvs_lucene_modules_become_one_archive_named_by_the_relocation_pom(tmp_path):
    run(CUVS_LUCENE, tmp_path, name="cuvs-lucene-amd64-cuda12", repository=lucene_repository(tmp_path))
    names = members(tmp_path / "out/cuvs-lucene-amd64-cuda12.tar.gz")
    assert {name.split("/")[4] for name in names} == {
        "cuvs-lucene",
        "cuvs-lucene-10.2",
        "cuvs-lucene-10.6",
        "cuvs-lucene-parent",
    }
    assert_checksums_match(tmp_path / "out/cuvs-lucene-amd64-cuda12.tar.gz")
    assert not any("_remote.repositories" in name or "cuvs-java" in name for name in names)
    identity = json.loads((tmp_path / "out/cuvs-lucene-amd64-cuda12.identity.json").read_text())
    assert identity["name"] == "com.nvidia.cuvs.lucene:cuvs-lucene"


def test_checksums_the_build_left_are_replaced_and_a_signature_gets_none(tmp_path):
    repository = lucene_repository(tmp_path)
    module = repository / "com/nvidia/cuvs/lucene/cuvs-lucene-10.6/26.12.0"
    for suffix in ("md5", "sha1", "sha256", "sha512"):
        (module / f"cuvs-lucene-10.6-26.12.0.jar.{suffix}").write_text("stale")
    (module / "cuvs-lucene-10.6-26.12.0.jar.asc").write_text("signature")
    run(CUVS_LUCENE, tmp_path, name="cuvs-lucene-amd64-cuda12", repository=repository)
    files = contents(tmp_path / "out/cuvs-lucene-amd64-cuda12.tar.gz")
    stem = "com/nvidia/cuvs/lucene/cuvs-lucene-10.6/26.12.0/cuvs-lucene-10.6-26.12.0"
    assert b"stale" not in files.values()
    assert sorted(name for name in files if name.startswith(f"{stem}.")) == [
        f"{stem}.jar",
        f"{stem}.jar.asc",  # kept, so the signing job refuses a bundle the build signed
        f"{stem}.jar.md5",
        f"{stem}.jar.sha1",
        f"{stem}.pom",
        f"{stem}.pom.md5",
        f"{stem}.pom.sha1",
    ]
    assert files[f"{stem}.jar.sha1"].decode() == hashlib.sha1(b"cuvs-lucene-10.6", usedforsecurity=False).hexdigest()


def test_a_jar_module_without_its_jar_or_another_version_fails(tmp_path):
    repository = lucene_repository(tmp_path)
    (repository / "com/nvidia/cuvs/lucene/cuvs-lucene-10.6/26.12.0/cuvs-lucene-10.6-26.12.0.jar").unlink()
    with pytest.raises(package_maven.PackageError, match="packaged as jar but has no"):
        run(CUVS_LUCENE, tmp_path, repository=repository)
    (repository / "com/nvidia/cuvs/lucene/cuvs-lucene-10.6/26.12.0").rename(
        repository / "com/nvidia/cuvs/lucene/cuvs-lucene-10.6/26.12.0-SNAPSHOT"
    )
    with pytest.raises(package_maven.PackageError, match="installed as"):
        run(CUVS_LUCENE, tmp_path, repository=repository)


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"unit": "conda:cuvs"}, "maven: release unit"),
        ({"source": "pypi"}, "directory or local-repository"),
        ({"directory": "../outside"}, "relative to the checkout"),
        ({"coordinate": "cuvs-java"}, "group:artifact"),
        ({"primary": "first"}, "plain or classifier"),
    ],
)
def test_bad_declarations_are_refused(tmp_path, override, message):
    cuvs_java_target(tmp_path)
    with pytest.raises(package_maven.PackageError, match=message):
        run({**CUVS_JAVA, **override}, tmp_path)


@pytest.mark.parametrize(
    ("argument", "value", "message"),
    [
        ("arch", "x86_64", "amd64 or arm64"),
        ("cuda", "cuda12", "numeric"),
        ("name", "cuvs-java-cuda12.9.2", r"\[A-Za-z0-9_-\]"),
    ],
)
def test_row_values_are_validated(tmp_path, argument, value, message):
    cuvs_java_target(tmp_path)
    with pytest.raises(package_maven.PackageError, match=message):
        run(CUVS_JAVA, tmp_path, **{argument: value})


def test_the_command_prints_the_catalog_config_and_fails_loudly(tmp_path, capsys):
    cuvs_java_target(tmp_path)
    arguments = [
        "--spec", json.dumps(CUVS_JAVA), "--version", VERSION, "--arch", "amd64", "--cuda-version", "12.9.2",
        "--artifact-name", "cuvs-java-amd64-cuda12", "--output-directory", "out", "--root", str(tmp_path),
    ]  # fmt: skip
    os.chdir(tmp_path)
    assert package_maven.main(arguments) == 0
    assert json.loads(capsys.readouterr().out)["release_catalog_key"] == "maven:cuvs-java"
    assert package_maven.main(arguments) == 1  # the archive exists: never overwritten
    assert "cannot package the Maven build" in capsys.readouterr().err


def fake_downloader(directory: Path) -> Path:
    directory.mkdir(parents=True)
    tool = directory / "rapids-download-from-github"
    tool.write_text('#!/usr/bin/env bash\necho "setup downloader: $*"\n')
    tool.chmod(0o755)
    return tool


def test_a_declared_name_is_served_from_the_local_repository_and_others_pass_through(tmp_path, monkeypatch):
    fake_downloader(tmp_path / "setup-tools")
    monkeypatch.setenv("PATH", f"{tmp_path / 'setup-tools'}{os.pathsep}{os.environ['PATH']}")
    shim = install_download_shim.install({"cuvs-java-cuda": "com.nvidia.cuvs:cuvs-java"}, tmp_path / "maven-tools")
    repository = lucene_repository(tmp_path)
    environment = {**os.environ, "MAVEN_LOCAL_REPO": str(repository), "RUNNER_TEMP": str(tmp_path)}
    served = subprocess.run(
        [str(shim), "cuvs-java-cuda12.9.2"], env=environment, capture_output=True, text=True, check=True
    )
    directory = Path(served.stdout.strip())
    # cuvs ci/build_lucene.sh wants pom.xml and exactly one unclassified cuvs-java JAR there.
    assert sorted(path.name for path in directory.iterdir()) == ["cuvs-java-26.12.0.jar", "pom.xml"]
    passed = subprocess.run(
        [str(shim), "cuvs_conda_cpp_libcuvs"], env=environment, capture_output=True, text=True, check=True
    )
    assert passed.stdout.strip() == "setup downloader: cuvs_conda_cpp_libcuvs"


def test_a_declared_name_without_the_unit_in_the_repository_fails(tmp_path, monkeypatch):
    fake_downloader(tmp_path / "setup-tools")
    monkeypatch.setenv("PATH", f"{tmp_path / 'setup-tools'}{os.pathsep}{os.environ['PATH']}")
    shim = install_download_shim.install({"cuvs-java-cuda": "com.nvidia.cuvs:cuvs-java"}, tmp_path / "maven-tools")
    environment = {**os.environ, "MAVEN_LOCAL_REPO": str(tmp_path / "empty"), "RUNNER_TEMP": str(tmp_path)}
    result = subprocess.run([str(shim), "cuvs-java-cuda13.4.3"], env=environment, capture_output=True, text=True)
    assert result.returncode != 0
    assert "exactly one version" in result.stderr


def test_the_shim_refuses_no_downloader_bad_declarations_or_installing_twice(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    with pytest.raises(install_download_shim.ShimError, match="must be installed"):
        install_download_shim.install({"a": "g:a"}, tmp_path / "tools")
    with pytest.raises(install_download_shim.ShimError, match="invalid artifact-name prefix"):
        install_download_shim.render({"a b": "g:a"}, "/bin/true")
    with pytest.raises(install_download_shim.ShimError, match="invalid Maven coordinate"):
        install_download_shim.render({"a": "g"}, "/bin/true")
    fake_downloader(tmp_path / "setup-tools")
    monkeypatch.setenv("PATH", f"{tmp_path / 'tools'}{os.pathsep}{tmp_path / 'setup-tools'}")
    install_download_shim.install({"a": "g:a"}, tmp_path / "tools")
    with pytest.raises(install_download_shim.ShimError, match="already installed"):
        install_download_shim.install({"a": "g:a"}, tmp_path / "tools")


def test_the_command_adds_the_shim_directory_to_the_jobs_path(tmp_path, monkeypatch):
    fake_downloader(tmp_path / "setup-tools")
    monkeypatch.setenv("PATH", f"{tmp_path / 'setup-tools'}{os.pathsep}{os.environ['PATH']}")
    github_path = tmp_path / "github-path"
    arguments = [
        "--downloads",
        '{"a": "g:a"}',
        "--directory",
        str(tmp_path / "tools"),
        "--github-path",
        str(github_path),
    ]
    assert install_download_shim.main(arguments) == 0
    assert github_path.read_text() == f"{tmp_path / 'tools'}\n"
    assert install_download_shim.main(["--downloads", "[]", "--directory", str(tmp_path / "other")]) == 1
