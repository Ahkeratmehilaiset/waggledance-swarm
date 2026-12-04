# SPDX-License-Identifier: BUSL-1.1
"""Publish the first wake index in a newly launched fleet's private run directory."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.wd_wake_offline_index import publish
from waggledance.core.bridge_log_reader import parse_bridge_json_object


def _record(path: Path, limit: int) -> dict:
    if path.resolve(strict=True) != path:
        raise ValueError("unexpected link in fleet record path")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized fleet record")
    return parse_bridge_json_object(data.decode("utf-8-sig"))


def _write_state(directory: Path, state: dict) -> None:
    pending = directory / "state.tmp"
    stream = pending.open("x", encoding="utf-8")
    try:
        with stream:
            json.dump(state, stream, separators=(",", ":"), ensure_ascii=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, directory / "state.json")
    finally:
        pending.unlink(missing_ok=True)


def publish_first(run: Path, log: Path) -> dict:
    run = run.absolute()
    fleet = _record(run / "wake-fleet.json", 65536)
    generation_path = run / "wake-log-generation.json"
    generation = _record(generation_path, 4096).get("generation")
    if (fleet.get("schema") != "wd.wake-fleet.v1" or fleet.get("fleet_run_id") != run.name
            or not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{32}", generation)):
        raise ValueError("invalid run identity or private log generation")
    log = log.resolve(strict=True)
    if not log.is_file() or log.is_relative_to(run):
        raise ValueError("expected a canonical log outside the fleet run directory")

    # Each launch has a fresh run directory. Only its first caller may create
    # the index. A repeated call cannot overwrite a result or race the writer.
    directory = run / "wake-index"
    directory.mkdir()
    identity = {"schema": "wd.wake-index-state.v1", "fleet_run_id": run.name,
                "generation": generation, "publisher_pid": os.getpid()}
    _write_state(directory, {**identity, "state": "building"})
    try:
        publication = publish(directory / "index.sqlite", log, generation_path)
        if publication.boundary.log.generation != generation:
            raise ValueError("fleet generation changed during first publication")
        ready = {**identity, "state": "ready", "boundary": asdict(publication.boundary)}
        _write_state(directory, ready)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        _write_state(directory, {**identity, "state": "failed", "error": str(exc)[:512]})
        raise
    return ready


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-directory", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    args = parser.parse_args()
    try:
        state = publish_first(args.run_directory, args.log)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"Wake index publication failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(state, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
