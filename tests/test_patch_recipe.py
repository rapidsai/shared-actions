# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

import argparse
import importlib.util
from pathlib import Path

import pytest

_PATCHER = Path(__file__).parents[1] / "release-candidate-dependencies" / "patch_recipe.py"
_PATCHER_SPEC = importlib.util.spec_from_file_location("patch_recipe", _PATCHER)
if _PATCHER_SPEC is None or _PATCHER_SPEC.loader is None:
    raise RuntimeError(f"unable to load recipe patcher: {_PATCHER}")
_PATCHER_MODULE = importlib.util.module_from_spec(_PATCHER_SPEC)
_PATCHER_SPEC.loader.exec_module(_PATCHER_MODULE)
_RAPIDS_CMAKE_SOURCE = "/candidate/rapids-cmake-source"


def test_recipe_patcher_adds_lock_metapackages_to_root_and_outputs():
    recipe = {
        "requirements": {"build": ["cmake"], "host": ["zlib"]},
        "outputs": [{"package": {"name": "example"}, "requirements": {"host": ["python"]}}],
    }

    _PATCHER_MODULE._add_requirements(recipe, "candidate-build-lock", "candidate-host-lock")
    _PATCHER_MODULE._add_requirements(recipe["outputs"][0], "candidate-build-lock", "candidate-host-lock")

    expected_root = {
        "build": ["cmake", "candidate-build-lock"],
        "host": ["zlib", "candidate-host-lock"],
    }
    expected_output = {
        "build": ["candidate-build-lock"],
        "host": ["python", "candidate-host-lock"],
    }
    if recipe["requirements"] != expected_root:
        pytest.fail("root recipe requirements did not receive both lock metapackages")
    if recipe["outputs"][0]["requirements"] != expected_output:
        pytest.fail("output requirements did not receive both lock metapackages")


def test_recipe_patcher_injects_locks_only_into_multi_output_build_targets():
    recipe = {
        "requirements": {"build": ["cmake"], "host": ["zlib"]},
        "outputs": [
            {
                "package": {"name": "library"},
                "build": {"script": {"content": "cmake --install build", "env": {"KEEP": "true"}}},
                "requirements": {"host": ["python"]},
            },
            {"package": {"name": "tests"}, "requirements": {"build": ["ninja"]}},
        ],
    }

    _PATCHER_MODULE._prepare_recipe_documents(
        recipe,
        "candidate-build-lock",
        "candidate-host-lock",
        _PATCHER_MODULE.CMakePin("deadbeef", _RAPIDS_CMAKE_SOURCE),
        set(),
    )

    if "requirements" in recipe:
        pytest.fail("multi-output recipe retained a forbidden top-level requirements field")
    expected_library_requirements = {
        "build": ["cmake", "candidate-build-lock"],
        "host": ["zlib", "python", "candidate-host-lock"],
    }
    if recipe["outputs"][0]["requirements"] != expected_library_requirements:
        pytest.fail("library output did not inherit shared and candidate requirements")
    output_script = recipe["outputs"][0]["build"]["script"]
    if (
        output_script["env"] != {"KEEP": "true"}
        or "-Drapids-cmake-sha=deadbeef" not in output_script["content"]
        or f"-DFETCHCONTENT_SOURCE_DIR_RAPIDS-CMAKE={_RAPIDS_CMAKE_SOURCE}" not in output_script["content"]
    ):
        pytest.fail("script-object content was not pinned without losing its environment")
    expected_test_requirements = {
        "build": ["cmake", "ninja", "candidate-build-lock"],
        "host": ["zlib", "candidate-host-lock"],
    }
    if recipe["outputs"][1]["requirements"] != expected_test_requirements:
        pytest.fail("test output did not inherit shared and candidate requirements")


def test_recipe_patcher_injects_locks_into_single_output_root():
    recipe = {
        "build": {"script": "cmake -S . -B build"},
        "requirements": {"build": ["cmake"], "host": ["zlib"]},
        "tests": [{"script": "cmake -S tests -B build"}],
    }

    _PATCHER_MODULE._prepare_recipe_documents(
        recipe,
        "candidate-build-lock",
        "candidate-host-lock",
        _PATCHER_MODULE.CMakePin("deadbeef", _RAPIDS_CMAKE_SOURCE),
        set(),
    )

    expected_requirements = {
        "build": ["cmake", "candidate-build-lock"],
        "host": ["zlib", "candidate-host-lock"],
    }
    if recipe["requirements"] != expected_requirements:
        pytest.fail("single-output root did not receive candidate requirements")
    if "-Drapids-cmake-sha=deadbeef" not in recipe["build"]["script"]:
        pytest.fail("package build script did not pin RAPIDS CMake")
    if "-Drapids-cmake-sha=deadbeef" in recipe["tests"][0]["script"]:
        pytest.fail("package test script unexpectedly pinned RAPIDS CMake")


def test_recipe_patcher_leaves_multi_output_tests_unmodified():
    recipe = {
        "outputs": [
            {"package": {"name": "library"}, "tests": [{"script": "ctest"}]},
            {"package": {"name": "bindings"}, "tests": [{"python": {"imports": ["bindings"]}}]},
        ]
    }

    _PATCHER_MODULE._prepare_recipe_documents(
        recipe,
        "candidate-build-lock",
        "candidate-host-lock",
        _PATCHER_MODULE.CMakePin("deadbeef", _RAPIDS_CMAKE_SOURCE),
        set(),
    )

    for output in recipe["outputs"]:
        if "requirements" in output["tests"][0]:
            pytest.fail("candidate recipe patcher modified a package test")


def test_recipe_patcher_pins_and_locks_shared_cache_build():
    recipe = {
        "cache": {
            "build": {"script": {"content": "./build.sh", "secrets": ["AWS_TOKEN"]}},
            "requirements": {"build": ["cmake"], "host": ["zlib"]},
        },
        "outputs": [{"package": {"name": "library"}}],
    }

    _PATCHER_MODULE._prepare_recipe_documents(
        recipe,
        "candidate-build-lock",
        "candidate-host-lock",
        _PATCHER_MODULE.CMakePin("deadbeef", _RAPIDS_CMAKE_SOURCE),
        set(),
    )

    if recipe["cache"]["requirements"] != {
        "build": ["cmake", "candidate-build-lock"],
        "host": ["zlib", "candidate-host-lock"],
    }:
        pytest.fail("shared cache build did not receive candidate lock packages")
    cache_script = recipe["cache"]["build"]["script"]
    if cache_script["secrets"] != ["AWS_TOKEN"] or "-Drapids-cmake-sha=deadbeef" not in cache_script["content"]:
        pytest.fail("shared cache build script was not pinned without losing its configuration")


def test_recipe_patcher_locks_staging_and_preserves_inheritance():
    recipe = {
        "source": {"path": "../../.."},
        "outputs": [
            {
                "staging": {"name": "libkvikio-build"},
                "build": {
                    "script": {
                        "content": "./build.sh -v -n libkvikio benchmarks",
                        "secrets": ["AWS_SESSION_TOKEN"],
                        "env": {"SCCACHE_CONF": "config"},
                    }
                },
                "requirements": {"build": ["cmake", "ninja"], "host": ["libcurl", "rapids-logger"]},
            },
            {"package": {"name": "libkvikio"}, "inherit": "libkvikio-build"},
            {"package": {"name": "libkvikio-tests"}, "inherit": "libkvikio-build"},
        ],
    }

    _PATCHER_MODULE._prepare_recipe_documents(
        recipe,
        "candidate-build-lock",
        "candidate-host-lock",
        _PATCHER_MODULE.CMakePin("deadbeef", _RAPIDS_CMAKE_SOURCE),
        set(),
    )

    for output in recipe["outputs"]:
        if "candidate-build-lock" not in output["requirements"]["build"]:
            pytest.fail("staging or inherited output lost its build lock")
        if "candidate-host-lock" not in output["requirements"]["host"]:
            pytest.fail("staging or inherited output lost its host lock")
    stage, library, tests = recipe["outputs"]
    if stage["staging"] != {"name": "libkvikio-build"}:
        pytest.fail("staging build identity changed")
    if stage["requirements"]["build"] != ["cmake", "ninja", "candidate-build-lock"]:
        pytest.fail("staging build dependencies changed")
    if stage["requirements"]["host"] != ["libcurl", "rapids-logger", "candidate-host-lock"]:
        pytest.fail("staging host dependencies changed")
    script = stage["build"]["script"]
    if "-Drapids-cmake-sha=deadbeef" not in script["content"]:
        pytest.fail("staging build lost the RAPIDS CMake pin")
    if "./build.sh -v -n libkvikio benchmarks" not in script["content"]:
        pytest.fail("staging build command changed")
    if script["secrets"] != ["AWS_SESSION_TOKEN"] or script["env"] != {"SCCACHE_CONF": "config"}:
        pytest.fail("staging script environment or secrets changed")
    if library["inherit"] != "libkvikio-build" or tests["inherit"] != "libkvikio-build":
        pytest.fail("library or tests lost staging inheritance")
    if recipe["source"] != {"path": "../../.."} or "requirements" in recipe or "cache" in recipe:
        pytest.fail("patcher changed the migrated multi-output recipe structure")


def test_recipe_patcher_adapts_exact_variant_spelling_from_local_config(tmp_path):
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text("package:\n  name: example\n  version: 1\n")
    (tmp_path / "conda_build_config.yaml").write_text("libcurl_version:\n  - ==8.13.0\n")

    keys = _PATCHER_MODULE._local_exact_variant_keys(recipe)

    expected = "libcurl ==${{ libcurl_version }}"
    if _PATCHER_MODULE._add_exact_operator("libcurl ${{ libcurl_version }}", keys) != expected:
        pytest.fail("recipe patcher did not add the local exact MatchSpec operator")
    if _PATCHER_MODULE._add_exact_operator(expected, keys) != expected:
        pytest.fail("recipe patcher duplicated the local exact MatchSpec operator")


def test_recipe_patcher_accepts_recipe_directory(tmp_path):
    recipe = tmp_path / "recipe"
    recipe.mkdir()
    expected = recipe / "recipe.yaml"
    expected.write_text("package:\n  name: example\n  version: 1\n")

    resolved = _PATCHER_MODULE._resolve_recipe(recipe, argparse.ArgumentParser())

    if resolved != expected:
        pytest.fail("recipe patcher did not resolve a recipe directory to recipe.yaml")


def test_recipe_patcher_copies_recipe_directory_with_recipe_yaml(tmp_path):
    recipe = tmp_path / "recipes" / "example"
    recipe.mkdir(parents=True)
    source_recipe = recipe / "recipe.yaml"
    source_recipe.write_text("package:\n  name: example\n  version: 1\n")
    (recipe / "build.sh").write_text("#!/usr/bin/env bash\n")

    destination = _PATCHER_MODULE._copy_recipe_directory(
        source_recipe,
        "candidate-build-lock",
        "candidate-host-lock",
    )

    if not destination.name.startswith(".example.release-candidate-"):
        pytest.fail("recipe patcher did not use a deterministic disposable directory")
    if not (destination / "recipe.yaml").is_file():
        pytest.fail("disposable recipe directory did not retain recipe.yaml")
    if not (destination / "build.sh").is_file():
        pytest.fail("disposable recipe directory did not retain recipe-local files")
