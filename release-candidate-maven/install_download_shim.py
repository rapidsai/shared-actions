# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Install maven-download.sh as rapids-download-from-github in front of the downloader dependency setup installed.

The release file declares, per Maven job, which artifact-name prefixes name a Maven build of an upstream unit
(``{"cuvs-java-cuda": "com.nvidia.cuvs:cuvs-java"}``). Those names are served from the row's local Maven
repository; every other name runs the downloader found on PATH when the shim is installed.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import shutil
import sys
from pathlib import Path

_PREFIX = re.compile(r"^[A-Za-z0-9_.-]+$")
_COORDINATE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+$")
TOOL = "rapids-download-from-github"


class ShimError(ValueError):
    """The declared downloads cannot be served."""


def render(downloads: dict, downloader: str) -> str:
    if not isinstance(downloads, dict) or not downloads:
        raise ShimError("declare at least one artifact-name prefix and its Maven coordinate")
    lines = [(Path(__file__).parent / "maven-download.sh").read_text()]
    # Longest prefix first, so a more specific declaration wins.
    for prefix in sorted(downloads, key=lambda item: (-len(item), item)):
        coordinate = downloads[prefix]
        if not isinstance(prefix, str) or _PREFIX.fullmatch(prefix) is None:
            raise ShimError(f"invalid artifact-name prefix {prefix!r}")
        if not isinstance(coordinate, str) or _COORDINATE.fullmatch(coordinate) is None:
            raise ShimError(f"invalid Maven coordinate {coordinate!r} for {prefix}")
        lines.append(
            f'if [[ "${{name}}" == {shlex.quote(prefix)}* ]]; then\n'
            f"  serve_from_local_repository {shlex.quote(coordinate)}\n"
            "  exit 0\nfi\n"
        )
    lines.append(f'exec {shlex.quote(downloader)} "$@"\n')
    return "".join(lines)


def install(downloads: dict, directory: Path) -> Path:
    downloader = shutil.which(TOOL)
    if downloader is None:
        raise ShimError(f"{TOOL} must be installed (by dependency setup) before the Maven download shim")
    directory.mkdir(parents=True, exist_ok=True)
    shim = directory / TOOL
    if Path(downloader).resolve() == shim.resolve():
        raise ShimError("the Maven download shim is already installed")
    shim.write_text(render(downloads, downloader))
    shim.chmod(0o755)
    return shim


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--downloads", required=True, help="JSON object of artifact-name prefix to group:artifact")
    parser.add_argument("--directory", type=Path, required=True, help="directory to add to PATH ahead of setup's")
    parser.add_argument("--github-path", type=Path, help="GITHUB_PATH file to add the directory to")
    args = parser.parse_args(argv)
    try:
        install(json.loads(args.downloads), args.directory)
        if args.github_path is not None:
            with args.github_path.open("a") as github_path:
                github_path.write(f"{args.directory}\n")
    except (ShimError, json.JSONDecodeError) as error:
        print(f"cannot install the Maven download shim: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
