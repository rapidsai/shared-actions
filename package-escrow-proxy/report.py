#!/usr/bin/env python3
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Record what a job took from the package escrow, from the proxy's request log.

The proxy (escrow_proxy.py) appends one JSON line per request. This writes one JSON record for the job: the snapshot,
the row it was (candidate job, family and matrix), what the escrow served, what it refused and how many bucket reads
failed. The row adds nothing to the run page; the run's verify job reads every row's record and writes one summary
(aggregate.py). Installers have no fallback while the proxy runs, so a job that succeeded installed only what its
record counts. Standard library only, like the proxy.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

_SNAPSHOT = re.compile(r"[0-9a-f]{64}")
_KINDS = ("conda-index", "conda-package", "pypi-index", "pypi-file", "unmapped")


def read_log(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        raise SystemExit(f"::error title=Package escrow::no request log at {path}: the escrow proxy never started")
    requests = []
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        try:
            entry = json.loads(line)
        except ValueError:
            entry = None
        valid = (
            isinstance(entry, dict)
            and entry.get("kind") in _KINDS
            and isinstance(entry.get("status"), int)
            and isinstance(entry.get("path"), str)
            and isinstance(entry.get("bytes"), int)
        )
        if not valid:
            raise SystemExit(f"::error title=Package escrow::{path.name} line {number} is not a proxy request record")
        requests.append(entry)
    return requests


def record(requests: list[dict[str, object]], snapshot: str, environment: dict[str, str]) -> dict[str, object]:
    served = [entry for entry in requests if entry["status"] in {200, 206} and entry.get("method") == "GET"]
    paths = {kind: {entry["path"] for entry in served if entry["kind"] == kind} for kind in _KINDS}
    refused = sorted(
        {(str(entry["kind"]), str(entry["path"])) for entry in requests if entry["status"] == 404},
        key=lambda item: (item[1], item[0]),
    )
    # The caller names its row (report/action.yml inputs). A reusable workflow's GITHUB_JOB names the job in that file,
    # the same for every row that calls it, so it is never a fallback: rows reported under it merge in the aggregate.
    for variable in ("RELEASE_CANDIDATE_JOB", "RELEASE_CANDIDATE_ARTIFACT_FAMILY"):
        if not environment.get(variable):
            raise SystemExit(f"::error title=Package escrow::{variable} is not set; the report cannot name its row")
    return {
        "schema_version": 1,
        "snapshot": snapshot,
        "attempt": int(environment.get("GITHUB_RUN_ATTEMPT") or 1),
        "row": {
            "job": environment["RELEASE_CANDIDATE_JOB"],
            "family": environment.get("RELEASE_CANDIDATE_ARTIFACT_FAMILY", ""),
            "cuda": environment.get("RELEASE_CANDIDATE_MATRIX_CUDA_VERSION", ""),
            "python": environment.get("RELEASE_CANDIDATE_MATRIX_PYTHON_VERSION", ""),
            "arch": environment.get("RELEASE_CANDIDATE_MATRIX_ARCH", ""),
            "image": environment.get("RELEASE_CANDIDATE_IMAGE_ROW", ""),
        },
        "served": {
            "conda_packages": len(paths["conda-package"]),
            "pypi_files": len(paths["pypi-file"]),
            "index_pages": len(paths["conda-index"]) + len(paths["pypi-index"]),
            "bytes": sum(int(entry["bytes"]) for entry in served),
        },
        "refused": [{"kind": kind, "path": path} for kind, path in refused],
        "errors": sum(1 for entry in requests if entry["status"] not in {200, 206, 404}),
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--record", required=True, type=Path, help="Where to write this job's JSON record.")
    arguments = parser.parse_args(argv)
    if not _SNAPSHOT.fullmatch(arguments.snapshot):
        raise SystemExit(f"::error title=Package escrow::snapshot {arguments.snapshot!r} is not valid")
    result = record(read_log(arguments.log), arguments.snapshot, dict(os.environ))
    arguments.record.parent.mkdir(parents=True, exist_ok=True)
    arguments.record.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
    sys.exit(0)
