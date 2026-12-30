#!/usr/bin/env python3
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Write one package escrow summary for a release run from every build row's record (report.py).

Each row that ran the escrow proxy uploads a JSON record of what the escrow served and refused. This reads them all,
counts a re-run row once (its latest attempt), and appends one table to the step summary, grouped by artifact family.
Refusals of packages the train builds itself are expected (a row asks the escrow before its local candidate channel
or wheels answer) and are listed apart. At most three warnings reach the run page: conda rows that took no conda
package from the escrow, refusals of anything else, and bucket read errors. A record for another snapshot than the
train's, or one that is not a record, is an error. Standard library only, like the proxy.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

LISTED = 20
_WHEEL_SUFFIX = re.compile(r"-cu[0-9]+$")
# Files rattler asks for before it falls back to repodata.json, which is the only index the escrow holds; their 404s
# happen in every conda row and are not refusals.
_PROBE = re.compile(r"notices\.json|repodata\.json\.(zst|bz2)|repodata_shards\.msgpack\.zst|run_exports\.json(\.zst)?")


def _fail(message: str) -> None:
    raise SystemExit(f"::error title=Package escrow summary::{message}")


def read_records(directory: Path) -> list[dict]:
    records = []
    for path in sorted(directory.rglob("*.json")) if directory.is_dir() else []:
        try:
            item = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            _fail(f"{path} is not readable: {error}")
        valid = (
            isinstance(item, dict)
            and item.get("schema_version") == 1
            and isinstance(item.get("snapshot"), str)
            and isinstance(item.get("attempt"), int)
            and isinstance(item.get("row"), dict)
            and isinstance(item.get("served"), dict)
            and isinstance(item.get("refused"), list)
            and isinstance(item.get("errors"), int)
        )
        if not valid:
            _fail(f"{path} is not a package escrow record")
        records.append(item)
    return records


def latest(records: list[dict]) -> list[dict]:
    """Each row's record from its latest attempt. Two different records for one row in one attempt are refused.

    A rerun row reports again in a later attempt, and a record may be downloaded twice (on its own and inside a merged
    artifact), but two jobs of one attempt reporting the same row means rows did not name themselves, and keeping one
    of them would hide the rest.
    """
    seen: dict[tuple[str, int], set[str]] = {}
    for item in records:
        key = (json.dumps(item["row"], sort_keys=True), item["attempt"])
        seen.setdefault(key, set()).add(json.dumps(item, sort_keys=True))
    for (row, attempt), bodies in sorted(seen.items()):
        if len(bodies) > 1:
            _fail(f"{len(bodies)} records of attempt {attempt} report the same row {row}; each job must name its row")
    rows: dict[str, dict] = {}
    for item in records:
        key = json.dumps(item["row"], sort_keys=True)
        if key not in rows or item["attempt"] > rows[key]["attempt"]:
            rows[key] = item
    return [rows[key] for key in sorted(rows)]


def package_name(kind: str, path: str) -> str:
    parts = path.strip("/").split("/")
    if kind == "pypi-index" and len(parts) >= 4:
        return parts[3]
    filename = parts[-1]
    if kind == "conda-package" or filename.endswith((".conda", ".tar.bz2")):
        stem = filename.removesuffix(".conda").removesuffix(".tar.bz2")
        return stem.rsplit("-", 2)[0]
    if kind == "pypi-file":
        return re.split(r"-[0-9]", filename, maxsplit=1)[0].replace("_", "-").lower()
    return filename or path


def train_packages(train: dict) -> set[str]:
    return {name for unit in train.get("release_units", []) for name in unit.get("packages", [])}


def _row_label(row: dict) -> str:
    matrix = " ".join(
        value for value in (row.get("cuda"), row.get("python"), row.get("arch"), row.get("image")) if value
    )
    return f"{row.get('job', '')} {matrix}".strip()


def summarize(records: list[dict], train: dict) -> tuple[str, list[str]]:
    snapshot = train.get("package_escrow", {}).get("snapshot", "")
    if not records:
        return f"### Package escrow snapshot `{snapshot}`\n\nNo build row reported escrow requests.\n", []
    others = sorted({item["snapshot"] for item in records} - {snapshot})
    if others:
        _fail(f"rows read snapshot {', '.join(others)}, not the train's {snapshot}")
    built = train_packages(train)
    families: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    empty_conda: list[str] = []
    own: dict[str, int] = defaultdict(int)
    unexpected: dict[str, int] = defaultdict(int)
    errors, error_rows = 0, 0
    for item in records:
        row, served = item["row"], item["served"]
        family = row.get("family") or "other"
        counts = families[family]
        counts[0] += 1
        counts[1] += int(served.get("conda_packages", 0))
        counts[2] += int(served.get("pypi_files", 0))
        if family == "conda" and not served.get("conda_packages"):
            counts[3] += 1
            empty_conda.append(_row_label(row))
        names = {
            package_name(str(entry.get("kind")), str(entry.get("path")))
            for entry in item["refused"]
            if not _PROBE.fullmatch(str(entry.get("path")).rsplit("/", 1)[-1])
        }
        for name in names:
            if _WHEEL_SUFFIX.sub("", name) in built or name in built:
                own[name] += 1
            else:
                unexpected[name] += 1
        if item["errors"]:
            errors += item["errors"]
            error_rows += 1
    lines = [
        f"### Package escrow snapshot `{snapshot}`",
        "",
        f"{len(records)} build rows reported what they took from the escrow.",
        "",
        "| family | rows | conda packages | PyPI files | conda rows with no escrow package |",
        "|---|---:|---:|---:|---:|",
        *(
            f"| {family} | {counts[0]} | {counts[1]} | {counts[2]} | {counts[3]} |"
            for family, counts in sorted(families.items())
        ),
        "",
    ]
    if own:
        lines += [
            "Refused but built by this train (served from the candidate channel or wheels): "
            + ", ".join(f"{name} ({count})" for name, count in sorted(own.items())),
            "",
        ]
    annotations = []
    if empty_conda:
        conda_rows = families["conda"][0]
        annotations.append(
            f"::warning title=Package escrow served no conda package::{len(empty_conda)} of {conda_rows} conda rows "
            "took no conda package from the escrow; see the run summary"
        )
        lines += ["<details><summary>Conda rows with no escrow package</summary>", ""]
        lines += [f"- {label}" for label in sorted(empty_conda)] + ["", "</details>", ""]
    if unexpected:
        ranked = sorted(unexpected.items(), key=lambda item: (-item[1], item[0]))
        shown = ", ".join(f"{name} ({count} rows)" for name, count in ranked[:LISTED])
        more = f" and {len(ranked) - LISTED} more" if len(ranked) > LISTED else ""
        annotations.append(
            f"::warning title=Package escrow refused {len(ranked)} packages::{shown}{more}; see the run summary"
        )
        lines += ["Refused and not built by this train (not in the snapshot):", ""]
        lines += [f"- `{name}` in {count} rows" for name, count in ranked] + [""]
    if errors:
        annotations.append(
            f"::warning title=Package escrow could not read the bucket {errors} times::in {error_rows} rows; "
            "see the proxy logs"
        )
    return "\n".join(lines) + "\n", annotations


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--records", required=True, type=Path, help="Directory holding the rows' records.")
    parser.add_argument("--train", required=True, type=Path, help="The run's release-train.json.")
    parser.add_argument("--summary", required=True, type=Path, help="The step summary file to append to.")
    arguments = parser.parse_args(argv)
    try:
        train = json.loads(arguments.train.read_text())
    except (OSError, ValueError) as error:
        _fail(f"the train {arguments.train} is not readable: {error}")
    summary, annotations = summarize(latest(read_records(arguments.records)), train)
    with arguments.summary.open("a") as handle:
        handle.write(summary)
    if annotations:
        print("\n".join(annotations))


if __name__ == "__main__":
    main()
    sys.exit(0)
