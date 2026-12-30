# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Packaging a Maven release row for the catalog, and serving declared same-run Maven downloads.

cudf and cuvs release/26.12 leave their Maven builds in three shapes (cudf ``output_jars/<classifier>``, cuvs-java
``java/cuvs-java/target``, cuvs-lucene's modules installed into the local Maven repository), and none of their scripts
writes the catalog archive the release file needs. cuvs ci/build_lucene.sh downloads cuvs-java by a GitHub artifact
name that no release row can publish.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "release-candidate-maven"))
sys.path.insert(0, str(ROOT / "release-candidate-dependencies"))

import install_download_shim  # noqa: E402

VERSION = "26.12.0"


def pom(group: str, artifact: str, version: str = VERSION, packaging: str | None = None) -> str:
    packaged = f"<packaging>{packaging}</packaging>" if packaging else ""
    return (
        '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
        f"<groupId>{group}</groupId><artifactId>{artifact}</artifactId><version>{version}</version>{packaged}</project>"
    )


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
