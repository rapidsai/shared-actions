# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]


@pytest.fixture
def candidate_wrapper(tmp_path):
    setup = (ROOT / "release-candidate-dependencies/setup.sh").read_text()
    # Execute the exact wrapper emitted by setup, without cloud provisioning.
    body = setup.split("cat >\"${tools}/rattler-build\" <<'EOF'\n", 1)[1].split("\nEOF\n", 1)[0]
    wrapper = tmp_path / "rattler-build"
    wrapper.write_text(body + "\n")
    original = tmp_path / "original-rattler-build"
    original.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@"\n')
    original.chmod(0o755)
    binaries = tmp_path / "bin"
    binaries.mkdir()
    python = binaries / "python3"
    python.write_text(f'#!/bin/bash\nexec {shlex.quote(sys.executable)} "$@"\n')
    python.chmod(0o755)
    variants = tmp_path / "train-variants.yaml"
    variants.write_text("python:\n  - '3.12'\n")
    environment = {
        **os.environ,
        "PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}",
        "RAPIDS_RELEASE_CANDIDATE_ORIGINAL_RATTLER_BUILD": str(original),
        "RAPIDS_RELEASE_CANDIDATE_RECIPE_PATCHER": str(ROOT / "release-candidate-dependencies/patch_recipe.py"),
        "RAPIDS_RELEASE_CANDIDATE_BUILD_LOCK_PACKAGE": "candidate-build-lock",
        "RAPIDS_RELEASE_CANDIDATE_HOST_LOCK_PACKAGE": "candidate-host-lock",
        "RAPIDS_RELEASE_CANDIDATE_RAPIDS_CMAKE_SHA": "a" * 40,
        "RAPIDS_RELEASE_CANDIDATE_RAPIDS_CMAKE_SOURCE": "/candidate/rapids-cmake-source",
        "RAPIDS_RELEASE_CANDIDATE_RATTLER_VARIANT_CONFIG": str(variants),
    }
    return wrapper, environment


@pytest.mark.parametrize("recipe_is_directory", [True, False], ids=["directory", "file"])
@pytest.mark.parametrize(
    "build_number,expected_variant",
    [("${{ GIT_DESCRIBE_NUMBER }}", ["--variant", "GIT_DESCRIBE_NUMBER=0"]), (7, [])],
    ids=["git-build-number", "literal-build-number"],
)
def test_candidate_build_preserves_frozen_build_number_and_locks(
    tmp_path, candidate_wrapper, recipe_is_directory, build_number, expected_variant
):
    wrapper, environment = candidate_wrapper
    recipe_directory = tmp_path / "logger recipe"
    recipe_directory.mkdir()
    recipe = recipe_directory / "recipe.yaml"
    recipe.write_text(
        yaml.safe_dump({"package": {"name": "rapids-logger", "version": "0.3.0"}, "build": {"number": build_number}})
    )
    recipe_argument = recipe_directory if recipe_is_directory else recipe
    arguments = ["build", "--recipe", str(recipe_argument), "--output-dir", str(tmp_path / "output directory")]
    result = subprocess.run(
        ["/bin/bash", str(wrapper), *arguments], env=environment, check=True, capture_output=True, text=True
    )
    forwarded = result.stdout.splitlines()
    patched_argument = Path(forwarded[2])
    patched_recipe = patched_argument / "recipe.yaml" if recipe_is_directory else patched_argument
    document = yaml.safe_load(patched_recipe.read_text())
    expected_arguments = [
        *arguments[:2],
        str(patched_argument),
        *arguments[3:],
        "--ignore-recipe-variants",
        "--variant-config",
        environment["RAPIDS_RELEASE_CANDIDATE_RATTLER_VARIANT_CONFIG"],
        *expected_variant,
    ]
    if forwarded != expected_arguments:
        pytest.fail(f"candidate renderer received different build inputs: {forwarded!r}")
    if document["build"]["number"] != build_number:
        pytest.fail("candidate recipe changed the producer's build-number expression")
    if document["requirements"] != {"build": ["candidate-build-lock"], "host": ["candidate-host-lock"]}:
        pytest.fail("candidate recipe lost its exact dependency locks")
    if patched_recipe == recipe or yaml.safe_load(recipe.read_text()).get("requirements"):
        pytest.fail("candidate build modified the original producer recipe")


def test_non_build_command_is_forwarded_without_recipe_patching(candidate_wrapper):
    wrapper, environment = candidate_wrapper
    arguments = ["--version"]
    result = subprocess.run(
        ["/bin/bash", str(wrapper), *arguments], env=environment, check=True, capture_output=True, text=True
    )
    if result.stdout.splitlines() != arguments:
        pytest.fail("candidate wrapper changed a non-build invocation")


def _treelite_recipe(tmp_path, local_value):
    recipe_directory = tmp_path / "libnvforest"
    recipe_directory.mkdir()
    (recipe_directory / "conda_build_config.yaml").write_text(yaml.safe_dump({"treelite_version_build": [local_value]}))
    recipe = recipe_directory / "recipe.yaml"
    recipe.write_text(
        yaml.safe_dump(
            {
                "package": {"name": "libnvforest", "version": "26.12.00"},
                "requirements": {"host": ["treelite ${{ treelite_version_build }}"]},
            }
        )
    )
    return recipe_directory


def _patch_treelite_recipe(tmp_path, candidate_wrapper, train_values):
    wrapper, environment = candidate_wrapper
    Path(environment["RAPIDS_RELEASE_CANDIDATE_RATTLER_VARIANT_CONFIG"]).write_text(
        yaml.safe_dump({"python": ["3.12"], "treelite_version_build": train_values})
    )
    recipe_directory = _treelite_recipe(tmp_path, "==4.8.1")
    result = subprocess.run(
        ["/bin/bash", str(wrapper), "build", "--recipe", str(recipe_directory)],
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )
    return recipe_directory, result


def _patched_host_requirements(result):
    patched = Path(result.stdout.splitlines()[2]) / "recipe.yaml"
    return yaml.safe_load(patched.read_text())["requirements"]["host"]


def test_candidate_build_keeps_an_exact_operator_the_train_variant_already_carries(tmp_path, candidate_wrapper):
    # Release run 46199648674: the train kept nvforest's "==4.8.1" and the patcher
    # added another "==", so rattler-build rejected "treelite ====4.8.1".
    _, result = _patch_treelite_recipe(tmp_path, candidate_wrapper, ["==4.8.1"])

    if result.returncode != 0:
        pytest.fail(f"candidate wrapper failed: {result.stderr}")
    if "treelite ${{ treelite_version_build }}" not in _patched_host_requirements(result):
        pytest.fail("candidate recipe added a second exact operator to a train value that already has one")


def test_candidate_build_adds_the_local_exact_operator_to_a_bare_train_variant(tmp_path, candidate_wrapper):
    _, result = _patch_treelite_recipe(tmp_path, candidate_wrapper, ["4.8.1"])

    if result.returncode != 0:
        pytest.fail(f"candidate wrapper failed: {result.stderr}")
    if "treelite ==${{ treelite_version_build }}" not in _patched_host_requirements(result):
        pytest.fail("candidate recipe lost the producer's exact operator for a bare train value")


def test_candidate_build_refuses_train_variants_that_mix_operator_spellings(tmp_path, candidate_wrapper):
    recipe_directory, result = _patch_treelite_recipe(tmp_path, candidate_wrapper, ["4.8.1", "==4.9.0"])

    if result.returncode == 0:
        pytest.fail("candidate wrapper accepted train values with and without an operator")
    if "treelite_version_build" not in result.stderr or "operator" not in result.stderr:
        pytest.fail(f"candidate wrapper did not explain the mixed spelling: {result.stderr}")
    if result.stdout.strip():
        pytest.fail("candidate wrapper forwarded a build after refusing the recipe")
    if list(recipe_directory.parent.glob(".libnvforest.release-candidate-*")):
        pytest.fail("candidate wrapper wrote a disposable recipe before refusing it")


def _escrow(tmp_path, environment, channels="conda-forge rapidsai"):
    config = tmp_path / "package-escrow/pixi-home/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[mirrors]\n"https://conda.anaconda.org/conda-forge" = ["http://127.0.0.1:1/conda/s/conda-forge"]\n'
    )
    return config, {
        **environment,
        "PACKAGE_ESCROW_SNAPSHOT": "a" * 64,
        "PACKAGE_ESCROW_RATTLER_CONFIG": str(config),
        "PACKAGE_ESCROW_CONDA_CHANNELS": channels,
    }


def _run(wrapper, environment, arguments):
    return subprocess.run(
        ["/bin/bash", str(wrapper), *arguments], env=environment, check=False, capture_output=True, text=True
    )


def test_an_escrowed_build_reads_its_conda_channels_only_through_the_escrow_mirrors(candidate_wrapper, tmp_path):
    # rattler-build does not read PIXI_HOME/config.toml, so without --config-file it resolved straight from
    # conda.anaconda.org while the escrow proxy served nothing (release run 50517240593).
    wrapper, environment = candidate_wrapper
    config, environment = _escrow(tmp_path, environment)
    arguments = [
        "build",
        "--experimental",
        "--channel",
        "/candidate/channel",
        "--channel",
        "file:///candidate/lock",
        "--channel",
        "conda-forge",
        "-c",
        "https://conda.anaconda.org/rapidsai/",
        "--channel=conda-forge",
    ]

    result = _run(wrapper, environment, arguments)

    if not (result.returncode == 0):
        pytest.fail(result.stderr)
    if not (result.stdout.splitlines() == [*arguments, "--config-file", str(config)]):
        pytest.fail('expected: result.stdout.splitlines() == [*arguments, "--config-file", str(config)]')


@pytest.mark.parametrize(
    "channel",
    ["nvidia", "https://conda.anaconda.org/rapidsai-nightly", "https://conda-cache.local.example/conda-forge"],
)
@pytest.mark.parametrize("form", ["--channel", "-c", "--channel="])
def test_an_escrowed_build_refuses_a_remote_channel_the_escrow_does_not_mirror(
    candidate_wrapper, tmp_path, channel, form
):
    wrapper, environment = candidate_wrapper
    _, environment = _escrow(tmp_path, environment)
    channel_arguments = [f"--channel={channel}"] if form == "--channel=" else [form, channel]

    result = _run(wrapper, environment, ["build", "--channel", "conda-forge", *channel_arguments])

    if result.returncode == 0:
        pytest.fail("the wrapper must refuse this build")
    if not (channel in result.stderr and "escrow" in result.stderr):
        pytest.fail('expected: channel in result.stderr and "escrow" in result.stderr')
    if result.stdout:
        pytest.fail("the original rattler-build must not run")


@pytest.mark.parametrize("override", [["--config-file", "/elsewhere.toml"], ["--config-file=/x.toml"], ["--no-config"]])
def test_an_escrowed_build_refuses_a_configuration_of_its_own(candidate_wrapper, tmp_path, override):
    wrapper, environment = candidate_wrapper
    _, environment = _escrow(tmp_path, environment)

    result = _run(wrapper, environment, ["build", "--channel", "conda-forge", *override])

    if not (result.returncode != 0 and "escrow" in result.stderr):
        pytest.fail('expected: result.returncode != 0 and "escrow" in result.stderr')
    if result.stdout:
        pytest.fail('expected: result.stdout == ""')


def test_an_escrowed_build_without_its_mirror_configuration_is_refused(candidate_wrapper, tmp_path):
    wrapper, environment = candidate_wrapper
    config, environment = _escrow(tmp_path, environment)
    config.unlink()

    result = _run(wrapper, environment, ["build", "--channel", "conda-forge"])

    if not (result.returncode != 0 and str(config) in result.stderr):
        pytest.fail("expected: result.returncode != 0 and str(config) in result.stderr")
    if result.stdout:
        pytest.fail('expected: result.stdout == ""')


def test_a_build_without_the_escrow_keeps_its_channels_and_configuration(candidate_wrapper):
    wrapper, environment = candidate_wrapper
    environment = {k: v for k, v in environment.items() if not k.startswith("PACKAGE_ESCROW_")}
    arguments = ["build", "--channel", "conda-forge", "--channel", "nvidia"]

    result = _run(wrapper, environment, arguments)

    if not (result.returncode == 0):
        pytest.fail(result.stderr)
    if not (result.stdout.splitlines() == arguments):
        pytest.fail("expected: result.stdout.splitlines() == arguments")


def _recording_original(tmp_path, environment, exit_code=0):
    """A rattler-build that records the package cache it was given and whether that cache existed."""
    record = tmp_path / "caches.txt"
    original = tmp_path / "recording-rattler-build"
    original.write_text(
        "#!/usr/bin/env bash\n"
        'exists=; [[ -d "${RATTLER_CACHE_DIR:-}" ]] && exists=yes\n'
        f'printf "%s %s\\n" "${{RATTLER_CACHE_DIR:-unset}}" "$exists" >>{shlex.quote(str(record))}\n'
        f"exit {exit_code}\n"
    )
    original.chmod(0o755)
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()
    return (
        record,
        runner_temp,
        {
            **environment,
            "RAPIDS_RELEASE_CANDIDATE_ORIGINAL_RATTLER_BUILD": str(original),
            "RUNNER_TEMP": str(runner_temp),
            "RATTLER_CACHE_DIR": "/github/home/.cache/rattler/cache",
        },
    )


def _logger_recipe(tmp_path):
    recipe = tmp_path / "logger" / "recipe.yaml"
    recipe.parent.mkdir()
    recipe.write_text(yaml.safe_dump({"package": {"name": "rapids-logger", "version": "0.3.0"}}))
    return recipe


def test_each_build_unpacks_packages_into_its_own_cache(candidate_wrapper, tmp_path):
    # Release build 50572071570: cudf's noarch script runs three rattler-build builds at once; they unpacked the same
    # packages into one shared cache and failed with "failed to remove existing cache directory ... Directory not
    # empty (os error 39)".
    wrapper, environment = candidate_wrapper
    record, runner_temp, environment = _recording_original(tmp_path, environment)
    recipe = _logger_recipe(tmp_path)

    for _ in range(2):
        result = _run(wrapper, environment, ["build", "--recipe", str(recipe)])
        if result.returncode != 0:
            pytest.fail(f"candidate wrapper failed: {result.stderr}")

    caches = [line.rsplit(" ", 1) for line in record.read_text().splitlines()]
    paths = [path for path, _exists in caches]
    if len(set(paths)) != 2 or any(exists != "yes" for _path, exists in caches):
        pytest.fail(f"each build needs its own existing package cache: {caches}")
    if any(Path(path).parent != runner_temp for path in paths):
        pytest.fail(f"a build's package cache belongs in the runner's temporary directory: {paths}")
    if any(Path(path).exists() for path in paths):
        pytest.fail("a build's package cache must be removed when the build ends")


def test_a_failed_build_keeps_its_exit_status_and_removes_its_cache(candidate_wrapper, tmp_path):
    wrapper, environment = candidate_wrapper
    record, _runner_temp, environment = _recording_original(tmp_path, environment, exit_code=3)

    result = _run(wrapper, environment, ["build", "--recipe", str(_logger_recipe(tmp_path))])

    if result.returncode != 3:
        pytest.fail(f"the wrapper must report rattler-build's own exit status, got {result.returncode}")
    (path, _exists) = record.read_text().strip().rsplit(" ", 1)
    if Path(path).exists():
        pytest.fail("a failed build's package cache must be removed too")


def test_a_command_other_than_build_keeps_the_shared_cache(candidate_wrapper, tmp_path):
    wrapper, environment = candidate_wrapper
    record, _runner_temp, environment = _recording_original(tmp_path, environment)

    result = _run(wrapper, environment, ["--version"])

    if result.returncode != 0 or record.read_text().split()[0] != "/github/home/.cache/rattler/cache":
        pytest.fail(f"a non-build command must keep the job's cache: {record.read_text()!r} {result.stderr}")
