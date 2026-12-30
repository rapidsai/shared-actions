# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""The escrow proxy: S3 request signing, the path allowlist, and serving a snapshot without boto3."""

import fnmatch
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1] / "package-escrow-proxy"
SPEC = importlib.util.spec_from_file_location("escrow_proxy", ROOT / "escrow_proxy.py")
assert SPEC is not None and SPEC.loader is not None
proxy = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = proxy  # dataclasses look the module up by name
SPEC.loader.exec_module(proxy)

SNAP = "a" * 64


# ----- aggregate: one summary for the run instead of one per row ------------------------------------------------------

AGGREGATE = ROOT / "aggregate.py"
_AGGREGATE_SPEC = importlib.util.spec_from_file_location("escrow_aggregate", AGGREGATE)
assert _AGGREGATE_SPEC is not None and _AGGREGATE_SPEC.loader is not None
aggregate_module = importlib.util.module_from_spec(_AGGREGATE_SPEC)
_AGGREGATE_SPEC.loader.exec_module(aggregate_module)
OTHER = "b" * 64


def record(
    job, family, *, conda=0, pypi=0, refused=(), errors=0, attempt=1, snapshot=SNAP, cuda="12.9.2", arch="amd64"
):
    return {
        "schema_version": 1,
        "snapshot": snapshot,
        "attempt": attempt,
        "row": {"job": job, "family": family, "cuda": cuda, "python": "3.12", "arch": arch, "image": ""},
        "served": {"conda_packages": conda, "pypi_files": pypi, "index_pages": 1, "bytes": 1},
        "refused": [{"kind": kind, "path": path} for kind, path in refused],
        "errors": errors,
    }


def run_aggregate(tmp_path, records, *, snapshot=SNAP):
    directory = tmp_path / "records"
    directory.mkdir(exist_ok=True)
    for index, item in enumerate(records):
        (directory / f"package-escrow-report-{index}").mkdir()
        (directory / f"package-escrow-report-{index}" / "report.json").write_text(json.dumps(item))
    train = tmp_path / "release-train.json"
    train.write_text(
        json.dumps(
            {
                "package_escrow": {"snapshot": snapshot},
                "release_units": [{"packages": ["librmm", "rmm"]}, {"packages": ["libraft"]}, {"packages": []}],
            }
        )
    )
    summary = tmp_path / "summary.md"
    summary.write_text("")
    result = subprocess.run(
        [sys.executable, str(AGGREGATE), "--records", str(directory), "--train", str(train), "--summary", str(summary)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result, summary.read_text()


def pypi_refusal(name):
    return ("pypi-index", f"/pypi/{SNAP}/simple/{name}/")


def test_the_run_gets_one_table_and_the_train_own_refusals_are_not_warnings(tmp_path):
    records = [
        record("rmm--conda-cpp-build", "conda", conda=40),
        record("rmm--conda-cpp-build", "conda", conda=41, arch="arm64"),
        record("rmm--wheel-build", "wheel", pypi=6, refused=[pypi_refusal("librmm-cu12"), pypi_refusal("pip")]),
        record("raft--wheel-build", "wheel", pypi=9, refused=[pypi_refusal("libraft-cu13"), pypi_refusal("rmm-cu13")]),
    ]

    result, summary = run_aggregate(tmp_path, records)

    assert result.returncode == 0, result.stderr
    assert f"### Package escrow snapshot `{SNAP}`" in summary
    assert "| conda | 2 | 81 | 0 | 0 |" in summary
    assert "| wheel | 2 | 0 | 15 | 0 |" in summary
    assert "librmm-cu12" in summary and "built by this train" in summary
    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning")]
    assert warnings == ["::warning title=Package escrow refused 1 packages::pip (1 rows); see the run summary"]


def test_conda_rows_that_took_nothing_from_the_escrow_are_one_warning(tmp_path):
    records = [record(f"job{index}--conda-cpp-build", "conda", conda=0) for index in range(3)]
    records.append(record("ok--conda-python-build", "conda", conda=12))

    result, summary = run_aggregate(tmp_path, records)

    assert result.returncode == 0, result.stderr
    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning")]
    assert warnings == [
        "::warning title=Package escrow served no conda package::3 of 4 conda rows took no conda package "
        "from the escrow; see the run summary"
    ]
    assert "| conda | 4 | 12 | 0 | 3 |" in summary


def test_bucket_errors_are_one_warning(tmp_path):
    result, _ = run_aggregate(
        tmp_path, [record("a", "conda", conda=1, errors=2), record("b", "conda", conda=1, errors=1)]
    )
    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning")]
    assert warnings == [
        "::warning title=Package escrow could not read the bucket 3 times::in 2 rows; see the proxy logs"
    ]


def test_a_rerun_row_counts_once_with_its_latest_attempt(tmp_path):
    records = [
        record("a--conda-cpp-build", "conda", conda=0, attempt=1),
        record("a--conda-cpp-build", "conda", conda=5, attempt=2),
    ]

    result, summary = run_aggregate(tmp_path, records)

    assert result.returncode == 0, result.stderr
    assert "| conda | 1 | 5 | 0 | 0 |" in summary
    assert "::warning" not in result.stdout


def test_two_rows_of_one_attempt_that_report_the_same_row_fail_the_aggregate(tmp_path):
    records = [record("build", "", conda=3, cuda="", arch=""), record("build", "", conda=9, cuda="", arch="")]

    result, summary = run_aggregate(tmp_path, records)

    assert result.returncode != 0
    assert "2 records of attempt 1 report the same row" in result.stdout + result.stderr
    assert summary == "", "a summary that merged distinct rows would undercount them"


def test_a_record_downloaded_twice_counts_once(tmp_path):
    # A row's record can arrive both on its own and inside an attempt's merged artifact if a merge did not delete it.
    item = record("a--conda-cpp-build", "conda", conda=5)

    result, summary = run_aggregate(tmp_path, [item, dict(item)])

    assert result.returncode == 0, result.stderr
    assert "| conda | 1 | 5 | 0 | 0 |" in summary


def test_a_record_from_another_snapshot_fails_the_aggregate(tmp_path):
    result, summary = run_aggregate(
        tmp_path, [record("a", "conda", conda=1), record("b", "conda", conda=1, snapshot=OTHER)]
    )
    assert result.returncode != 0
    assert OTHER in result.stdout + result.stderr and summary == ""


def test_an_unreadable_record_fails_the_aggregate(tmp_path):
    result, summary = run_aggregate(tmp_path, [{"schema_version": 9}])
    assert result.returncode != 0 and summary == ""


def test_no_records_is_said_plainly_and_is_not_an_error(tmp_path):
    result, summary = run_aggregate(tmp_path, [])
    assert result.returncode == 0, result.stderr
    assert "No build row reported" in summary and "::warning" not in result.stdout


ROW_RECORDS = "package-escrow-report-*"
MERGED_RECORDS = "package-escrow-reports-*"


def test_summarize_action_downloads_every_row_record_and_aggregates_them():
    action = yaml.safe_load((ROOT / "summarize" / "action.yml").read_text())
    rows, merged, aggregate, _count, _merge = action["runs"]["steps"]
    for download in (rows, merged):
        assert download["uses"] == "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"
    assert rows["with"]["pattern"] == ROW_RECORDS
    # A re-run attempt also reads the records earlier attempts already merged.
    assert merged["with"]["pattern"] == MERGED_RECORDS
    assert rows["with"]["path"] == "${{ runner.temp }}/package-escrow-records/rows"
    assert merged["with"]["path"] == "${{ runner.temp }}/package-escrow-records/merged"
    assert '"${ACTION_PATH}/../aggregate.py"' in aggregate["run"]
    assert '--records "${RUNNER_TEMP}/package-escrow-records"' in aggregate["run"]
    assert '--summary "${GITHUB_STEP_SUMMARY}"' in aggregate["run"]


def test_summarize_action_merges_the_row_records_into_one_artifact_per_attempt():
    # Release run 50582001203 listed 146 package-escrow-report-* artifacts, one per build row, burying the rest.
    action = yaml.safe_load((ROOT / "summarize" / "action.yml").read_text())
    _rows, _merged, aggregate, count, merge = action["runs"]["steps"]
    assert merge["uses"] == "actions/upload-artifact/merge@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
    settings = merge["with"]
    assert settings["name"] == "package-escrow-reports-${{ github.run_attempt }}"
    assert settings["pattern"] == ROW_RECORDS
    assert settings["delete-merged"] is True
    assert settings["separate-directories"] is True
    assert settings["retention-days"] == 14
    # The merge runs even when the summary fails, but only when this attempt's rows left records: merging none fails.
    assert merge["if"] == "${{ always() && steps.count.outputs.records != '0' }}"
    assert count["id"] == "count" and "package-escrow-records/rows" in count["run"]
    # The two artifact names never match each other's pattern, so a merged artifact is never merged again.

    assert not fnmatch.fnmatchcase("package-escrow-reports-2", ROW_RECORDS)
    assert not fnmatch.fnmatchcase("package-escrow-report-2-0f1e", MERGED_RECORDS)
    assert action["runs"]["steps"].index(aggregate) < action["runs"]["steps"].index(merge)


def test_a_rerun_reads_an_earlier_attempts_merged_records_with_its_own(tmp_path):
    directory = tmp_path / "records"
    earlier = directory / "merged/package-escrow-reports-1"
    for index, item in enumerate(
        [record("a--conda-cpp-build", "conda", conda=0, attempt=1), record("b--conda-cpp-build", "conda", conda=3)]
    ):
        (earlier / f"package-escrow-report-1-{index}").mkdir(parents=True)
        (earlier / f"package-escrow-report-1-{index}" / "report.json").write_text(json.dumps(item))
    (directory / "rows/package-escrow-report-2-0").mkdir(parents=True)
    (directory / "rows/package-escrow-report-2-0/report.json").write_text(
        json.dumps(record("a--conda-cpp-build", "conda", conda=5, attempt=2))
    )

    rows = aggregate_module.latest(aggregate_module.read_records(directory))

    assert sorted((row["row"]["job"], row["attempt"], row["served"]["conda_packages"]) for row in rows) == [
        ("a--conda-cpp-build", 2, 5),
        ("b--conda-cpp-build", 1, 3),
    ]


def test_installer_probes_for_files_the_escrow_does_not_index_are_not_refusals(tmp_path):
    # rattler asks for notices, compressed and sharded repodata before it falls back to repodata.json; the escrow
    # indexes only repodata.json, so these 404s happen in every conda row.
    probes = [
        ("unmapped", f"/conda/{SNAP}/conda-forge/notices.json"),
        ("unmapped", f"/conda/{SNAP}/conda-forge/linux-64/repodata.json.zst"),
        ("unmapped", f"/conda/{SNAP}/conda-forge/linux-64/repodata.json.bz2"),
        ("unmapped", f"/conda/{SNAP}/conda-forge/noarch/repodata_shards.msgpack.zst"),
        ("unmapped", f"/conda/{SNAP}/conda-forge/linux-64/run_exports.json"),
        ("unmapped", f"/conda/{SNAP}/conda-forge/linux-64/run_exports.json.zst"),
    ]

    result, summary = run_aggregate(tmp_path, [record("a--conda-cpp-build", "conda", conda=5, refused=probes)])

    assert result.returncode == 0, result.stderr
    assert "::warning" not in result.stdout
    assert "notices.json" not in summary


def test_an_unmapped_package_path_is_still_a_refusal(tmp_path):
    # The proxy once refused every name starting with "_" (such as _openmp_mutex) as an unmapped path.
    refused = [("unmapped", f"/conda/{SNAP}/conda-forge/linux-64/_openmp_mutex-4.5-20_gnu.conda")]

    result, _ = run_aggregate(tmp_path, [record("a--conda-cpp-build", "conda", conda=5, refused=refused)])

    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning")]
    assert warnings == [
        "::warning title=Package escrow refused 1 packages::_openmp_mutex (1 rows); see the run summary"
    ]
