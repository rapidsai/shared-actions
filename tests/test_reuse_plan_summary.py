# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""A release run's reuse summary: one line per build reason and one per job, outcome and matrix of rows.

The table of every row and its whole outcome ran to 226 lines on 26.12 (release run 49933535273). Create/Update
Train's summary already condenses its plan this way (release-tracking scripts/plan_summary.py); the release run's
own summary now does too. The train-mode table stays whole: it is the plan's record (reuse-plan.md).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "release-candidate-dependencies"))

import reuse_plan

RUNS = "https://github.com/rapidsai/release-tracking/actions/runs"
TOOLING_MOVE = (
    "builds: tooling: gha-tools a1 → b2, shared-workflows {old} → f8f0e21 (since run 1.1); upstream: x builds"
)


def summary(outcomes, reused_jobs=(), **options):
    return reuse_plan._summary(list(outcomes), list(reused_jobs), RUNS, **options)


def table(text, header):
    lines = text.splitlines()
    start = lines.index(header)
    rows = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        rows.append(line)
    return rows


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        (TOOLING_MOVE.format(old="98ed71c"), "tooling: shared-workflows → f8f0e21"),
        ("builds: tooling: gha-tools a1 → b2 (since run 1.1)", "tooling: gha-tools → b2"),
        ("builds: tooling: development keys switched on (since run 1.1)", "tooling: development keys switched on"),
        ("builds: release-file settings: candidate-job, script (since run 1.1)", "release-file settings changed"),
        ("builds: no earlier build of this row", "no earlier build of this row"),
        (
            "builds: CI image: ci-conda 13.4.3, 3.12, amd64 builds; upstream: x builds",
            "CI image: ci-conda 13.4.3, 3.12, amd64 builds",
        ),
    ],
)
def test_a_row_is_counted_under_its_first_reason_only(outcome, reason):
    assert reuse_plan.build_reason(outcome) == reason


def test_rows_building_for_one_change_share_one_reason_line():
    outcomes = [
        ("cudf--conda-cpp-build", "12.9.2, 3.12, amd64", TOOLING_MOVE.format(old="98ed71c")),
        ("cudf--conda-cpp-build", "12.9.2, 3.12, arm64", TOOLING_MOVE.format(old="63c8d0d")),
        ("rmm--wheel-build", "13.4.3, 3.13, amd64", "builds: release-file settings: candidate-job, script"),
        ("rmm--wheel-build", "13.4.3, 3.13, arm64", "builds: release-file settings: node_type, script"),
        ("kvikio--conda-cpp-build", "13.4.3, 3.12, amd64", "reused from run 400.1"),
    ]
    text = summary(outcomes)
    assert "<summary>Why rows build (2 reasons)</summary>" in text
    assert table(text, "| Rows | Reason |") == [
        "| 2 | tooling: shared-workflows → f8f0e21 |",
        "| 2 | release-file settings changed |",
    ]


def test_a_jobs_rows_are_written_as_one_matrix_per_outcome():
    outcomes = [
        ("cudf--conda-cpp-build", f"{cuda}, 3.12, {arch}", "builds: no earlier build of this row")
        for cuda in ("12.9.2", "13.4.3")
        for arch in ("amd64", "arm64")
    ] + [
        ("rmm--wheel-build", "13.4.3, 3.13, amd64", "reused from run 400.1"),
        ("rmm--wheel-build", "13.4.3, 3.14, amd64", "reused from run 400.1"),
        ("rmm--wheel-build", "13.4.3, 3.13, arm64", "builds: no earlier build of this row"),
    ]
    text = summary(outcomes, note="Planned by Create/Update Train run 7.1.")
    assert "<summary>Rows by job and outcome (7 rows, 3 lines)</summary>" in text
    assert "Planned by Create/Update Train run 7.1." in text
    link = f"[run 400.1]({RUNS}/400/attempts/1)"
    assert table(text, "| Job | Rows | Matrix | Outcome |") == [
        "| cudf--conda-cpp-build | 4 | CUDA 12.9.2, 13.4.3 · Python 3.12 · arch amd64, arm64 | build |",
        "| rmm--wheel-build | 1 | CUDA 13.4.3 · Python 3.13 · arch arm64 | build |",
        f"| rmm--wheel-build | 2 | CUDA 13.4.3 · Python 3.13, 3.14 · arch amd64 | reused from {link} |",
    ]


def test_rows_that_are_not_a_full_matrix_are_split_until_each_line_is_one():
    outcomes = [
        ("cuml--conda-python-build", label, "builds: no earlier build of this row")
        for label in ("12.9.2, 3.12, amd64", "12.9.2, 3.13, amd64", "13.4.3, 3.12, amd64")
    ]
    lines = table(summary(outcomes), "| Job | Rows | Matrix | Outcome |")
    assert sorted(lines) == [
        "| cuml--conda-python-build | 1 | CUDA 13.4.3 · Python 3.12 · arch amd64 | build |",
        "| cuml--conda-python-build | 2 | CUDA 12.9.2 · Python 3.12, 3.13 · arch amd64 | build |",
    ]


def test_rows_with_the_same_label_are_counted_not_hidden():
    # Wheel rows that differ only in package-name share a label.
    outcomes = [("rapids-logger--wheel-build", "13.4.3, 3.12, amd64", "builds: no earlier build of this row")] * 2
    assert table(summary(outcomes), "| Job | Rows | Matrix | Outcome |") == [
        "| rapids-logger--wheel-build | 2 | CUDA 13.4.3 · Python 3.12 · arch amd64 | build |"
    ]


def test_image_rows_name_their_image():
    outcomes = [
        ("ci-imgs--candidate-images", f"ci-conda 13.4.3, 3.12, {arch}", "reused from run 400.1")
        for arch in ("amd64", "arm64")
    ]
    (line,) = table(summary(outcomes), "| Job | Rows | Matrix | Outcome |")
    assert line.startswith(
        "| ci-imgs--candidate-images | 2 | image ci-conda · CUDA 13.4.3 · Python 3.12 · arch amd64, arm64 |"
    )


@pytest.mark.parametrize(
    ("label", "outcome"),
    [("13.4.3 3.12 amd64", "reused from run 400.1"), ("13.4.3, 3.12, amd64", "skipped")],
)
def test_a_row_this_summary_cannot_describe_is_refused(label, outcome):
    with pytest.raises(reuse_plan.PlanError):
        summary([("cudf--conda-cpp-build", label, outcome)])


def test_the_train_plan_keeps_every_row_and_its_whole_outcome():
    # reuse-plan.md is the train's record; Create/Update Train condenses it for its own page.
    outcome = "builds: release-file settings: candidate-job, script (since run 1.1)"
    text = summary([("rmm--wheel-build", "13.4.3, 3.13, amd64", outcome)], condensed=False)
    assert "| Job | Row | Outcome |" in text
    linked = f"builds: release-file settings: candidate-job, script (since [run 1.1]({RUNS}/1/attempts/1))"
    assert f"| rmm--wheel-build | 13.4.3, 3.13, amd64 | {linked} |" in text
    assert "Why rows build" not in text


def test_the_development_notice_and_reused_job_count_stay_on_top():
    text = summary(
        [("kvikio--conda-cpp-build", "13.4.3, 3.12, amd64", "reused from run 400.1")],
        ["kvikio--conda-cpp-build"],
        development=True,
    )
    assert (
        text.index("Development: the tooling commits")
        < text.index("## Reuse plan")
        < text.index("1 jobs reused in full")
    )
