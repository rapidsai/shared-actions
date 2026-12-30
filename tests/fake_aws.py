# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

"""A stand-in for the AWS CLI that serves a local directory, for tests that run the scripts."""

FAKE_AWS = r"""#!/usr/bin/env python3
import base64, hashlib, json, os, sys
from pathlib import Path

root = Path(os.environ["FAKE_S3"])
args = sys.argv[1:]
with open(os.environ["AWS_CALLS"], "a") as calls:
    calls.write(" ".join(args) + "\n")
def value(flag):
    return args[args.index(flag) + 1]
assert args[0] == "s3api", args
operation = args[1]
failure = os.environ.get("FAKE_AWS_FAIL", "")
if failure.split("=", 1)[0] == operation:
    print(failure.split("=", 1)[1], file=sys.stderr)
    sys.exit(254)
path = root / value("--bucket") / value("--key") if "--key" in args else None
# The build roles may list only under a prefix (their s3:ListBucket has an s3:prefix condition), so S3 answers a
# read of a missing key with 403 AccessDenied, not 404.
if os.environ.get("FAKE_AWS_MISSING_IS_DENIED") and operation in ("head-object", "get-object") and not path.is_file():
    name = "HeadObject" if operation == "head-object" else "GetObject"
    print(f"An error occurred (AccessDenied) when calling the {name} operation: Access Denied", file=sys.stderr)
    sys.exit(254)
if operation == "list-objects-v2":
    base = root / value("--bucket")
    prefix = value("--prefix")
    keys = sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file())
    print(json.dumps({"Contents": [{"Key": k} for k in keys if k.startswith(prefix)]}))
elif operation == "head-object":
    if not path.is_file():
        print("An error occurred (404) when calling the HeadObject operation: Not Found", file=sys.stderr)
        sys.exit(254)
    data = path.read_bytes()
    print(json.dumps({"ChecksumSHA256": base64.b64encode(hashlib.sha256(data).digest()).decode(),
                      "ContentLength": len(data), "VersionId": "v-" + hashlib.sha256(data).hexdigest()[:8]}))
elif operation == "get-object":
    if not path.is_file():
        print("An error occurred (NoSuchKey) when calling the GetObject operation", file=sys.stderr)
        sys.exit(254)
    Path(args[-1]).write_bytes(path.read_bytes())
    print(json.dumps({}))
elif operation == "put-object":
    body = Path(value("--body")).read_bytes()
    if path.exists():
        print("An error occurred (PreconditionFailed) when calling the PutObject operation", file=sys.stderr)
        sys.exit(254)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    print(json.dumps({}))
else:
    print("unexpected aws call: " + " ".join(args), file=sys.stderr)
    sys.exit(2)
"""
