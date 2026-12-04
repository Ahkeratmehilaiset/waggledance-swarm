# SPDX-License-Identifier: BUSL-1.1
"""Read one dispatch lookup at a caller-pinned offline index boundary.

Pass the published Boundary as JSON (the dataclass shape), separate paths
for the log and private generation record, and a wire-typed revision.
Use --lookup-json-base64 for a single encoded lookup object with boundary
and revision in place of the two raw JSON arguments.
Exit 0 reports evidence at that boundary, including closure and controls.
Exit 1 reports unknown coverage with a null result. Exit 2 is CLI usage.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import asdict
import json
from pathlib import Path
import re
import sys
from typing import Sequence


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.wd_wake_offline_index import (  # noqa: E402
    Boundary,
    MAX_LOG_BYTES,
    LogBoundary,
    lookup,
)
from waggledance.core.bridge_log_reader import parse_bridge_json_object  # noqa: E402


SCHEMA = "wd.wake-dispatch-read.v1"
MAX_LOOKUP_BASE64_CHARS = 16384


def _boundary(data: object) -> Boundary:
    if not isinstance(data, dict) or set(data) != {"snapshot_id", "log"}:
        raise ValueError("invalid published boundary fields")
    snapshot_id = data["snapshot_id"]
    log = data["log"]
    if (
        type(snapshot_id) is not int or snapshot_id < 1
        or not isinstance(log, dict)
        or set(log) != {"file_identity", "generation", "offset", "prefix_sha256"}
    ):
        raise ValueError("invalid published boundary")
    if (
        type(log["offset"]) is not int or not 0 <= log["offset"] <= MAX_LOG_BYTES
        or any(not isinstance(log[key], str) or not log[key] for key in
               ("file_identity", "generation", "prefix_sha256"))
        or re.fullmatch(r"[0-9a-f]{64}", log["prefix_sha256"]) is None
    ):
        raise ValueError("invalid published log boundary")
    return Boundary(snapshot_id, LogBoundary(**log))


def _decode_lookup(text: str) -> dict:
    if not 1 <= len(text) <= MAX_LOOKUP_BASE64_CHARS:
        raise ValueError("lookup base64 length is outside 1..16384 characters")
    raw = base64.b64decode(text, validate=True)
    if base64.b64encode(raw).decode("ascii") != text:
        raise ValueError("lookup base64 is not in canonical standard form")
    data = parse_bridge_json_object(raw.decode("utf-8", errors="strict"))
    if set(data) != {"boundary", "revision"}:
        raise ValueError("lookup JSON must contain exactly boundary and revision")
    return data

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--wake-generation-path", type=Path, required=True)
    parser.add_argument("--boundary-json", help="published Boundary as JSON")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--revision-json", help="exact task revision as JSON, including null")
    parser.add_argument("--lookup-json-base64", help="standard base64 of UTF-8 JSON with boundary and revision")
    parser.add_argument("--responder", required=True)
    args = parser.parse_args(argv)
    encoded = args.lookup_json_base64
    if encoded is None:
        if args.boundary_json is None or args.revision_json is None:
            parser.error("provide both --boundary-json and --revision-json, or --lookup-json-base64")
    elif args.boundary_json is not None or args.revision_json is not None:
        parser.error("--lookup-json-base64 cannot be combined with --boundary-json or --revision-json")

    common = {"schema": SCHEMA, "authority_effect": "none"}
    try:
        if encoded is None:
            boundary_data = parse_bridge_json_object(args.boundary_json)
            revision = json.loads(args.revision_json)
        else:
            lookup_data = _decode_lookup(encoded)
            boundary_data = lookup_data["boundary"]
            revision = lookup_data["revision"]
        boundary = _boundary(boundary_data)
        if revision is not None and type(revision) not in (str, int, bool):
            raise ValueError("unsupported request revision")
        log = args.log.resolve(strict=True)
        generation = args.wake_generation_path.resolve(strict=True)
        if not log.is_file() or not generation.is_file():
            raise ValueError("expected files for the canonical log and private generation")
        if generation.parent == log.parent or generation.samefile(log):
            raise ValueError("wake generation must be separate from the canonical log directory")
        result = lookup(
            args.index, log, generation, boundary,
            request_id=args.request_id, revision=revision, responder=args.responder,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({**common, "coverage": "unknown", "result": None, "reason": str(exc)}))
        return 1
    print(json.dumps({
        **common, "coverage": "known",
        "query": {"request_id": args.request_id, "revision": revision, "responder": args.responder},
        "result": asdict(result),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())