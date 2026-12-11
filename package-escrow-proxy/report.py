#!/usr/bin/env python3
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Summarize what a job took from the package escrow, from the proxy's request log.

The proxy (escrow_proxy.py) appends one JSON line per request. This writes a Markdown table to the step summary and
prints a ::notice with the snapshot and what it served, plus a ::warning for requests the snapshot could not answer
(packages it does not hold) and for bucket errors. Installers have no fallback while the proxy runs, so a job that
succeeded with this report installed only what the report counts. Standard library only, like the proxy.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_SNAPSHOT = re.compile(r"[0-9a-f]{64}")
_KINDS = ("conda-index", "conda-package", "pypi-index", "pypi-file", "unmapped")
LISTED = 20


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


def summarize(requests: list[dict[str, object]], snapshot: str) -> tuple[str, list[str]]:
    served = [entry for entry in requests if entry["status"] in {200, 206} and entry.get("method") == "GET"]
    packages = {kind: {entry["path"] for entry in served if entry["kind"] == kind} for kind in _KINDS}
    sent = sum(int(entry["bytes"]) for entry in served)
    refused = sorted({str(entry["path"]) for entry in requests if entry["status"] == 404})
    errors = [entry for entry in requests if entry["status"] not in {200, 206, 404}]
    conda, pypi = len(packages["conda-package"]), len(packages["pypi-file"])
    rows = [
        ("conda packages", conda),
        ("PyPI files", pypi),
        ("index pages", len(packages["conda-index"]) + len(packages["pypi-index"])),
        ("refused (not in the snapshot)", len(refused)),
        ("bucket errors", len(errors)),
    ]
    summary = [
        f"### Package escrow snapshot `{snapshot}`",
        "",
        f"Every conda and PyPI download in this job went through the escrow proxy ({sent} bytes served).",
        "",
        "| requests | count |",
        "|---|---:|",
        *(f"| {label} | {count} |" for label, count in rows),
        "",
    ]
    annotations = [
        f"::notice title=Package escrow::snapshot {snapshot}: served {conda} conda packages and {pypi} PyPI files"
    ]
    if refused:
        shown = ", ".join(refused[:LISTED]) + (f" and {len(refused) - LISTED} more" if len(refused) > LISTED else "")
        annotations.append(
            f"::warning title=Package escrow refused {len(refused)} requests::not in the snapshot: {shown}"
        )
        summary += ["Refused (not in the snapshot):", "", *(f"- `{path}`" for path in refused[:LISTED]), ""]
    if errors:
        annotations.append(
            f"::warning title=Package escrow could not read the bucket {len(errors)} times::see the proxy log"
        )
    if not conda and not pypi:
        annotations.append(
            "::warning title=Package escrow served no package::no conda package or PyPI file came from the escrow"
        )
    return "\n".join(summary) + "\n", annotations


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--summary", required=True, type=Path, help="The step summary file to append to.")
    arguments = parser.parse_args(argv)
    if not _SNAPSHOT.fullmatch(arguments.snapshot):
        raise SystemExit(f"::error title=Package escrow::snapshot {arguments.snapshot!r} is not valid")
    summary, annotations = summarize(read_log(arguments.log), arguments.snapshot)
    with arguments.summary.open("a") as handle:
        handle.write(summary)
    print("\n".join(annotations))


if __name__ == "__main__":
    main()
    sys.exit(0)
