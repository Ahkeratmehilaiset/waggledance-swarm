# SPDX-License-Identifier: BUSL-1.1
"""Publish verified index boundaries in a newly launched fleet's private directory."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.wd_wake_offline_index import CoverageUnknown, IncompleteFinalRow, publish
from waggledance.core.bridge_log_reader import _file_identity, _open_log, parse_bridge_json_object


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
        # A Windows monitor reading an older snapshot may briefly deny delete
        # sharing. Keep that snapshot intact until the atomic rename succeeds.
        deadline = time.monotonic() + 1
        while True:
            try:
                os.replace(pending, directory / "state.json")
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    finally:
        pending.unlink(missing_ok=True)


def _read_run_generation(run: Path) -> str:
    fleet = _record(run / "wake-fleet.json", 65536)
    generation = _record(run / "wake-log-generation.json", 4096).get("generation")
    if (fleet.get("schema") != "wd.wake-fleet.v1" or fleet.get("fleet_run_id") != run.name
            or not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{32}", generation)):
        raise ValueError("invalid run identity or private log generation")
    return generation


def _launcher_generation(run: Path) -> str | None:
    directory = os.environ.get("WD_WAKE_PUBLISHER_RUN")
    run_id = os.environ.get("WD_WAKE_PUBLISHER_RUN_ID")
    generation = os.environ.get("WD_WAKE_PUBLISHER_GENERATION")
    if directory is None and run_id is None and generation is None:
        return None
    if (not directory or Path(directory) != run or run.resolve(strict=True) != run
            or run_id != run.name or not re.fullmatch(r"[a-f0-9]{32}", generation or "")):
        raise ValueError("private publisher launch identity does not match the run directory")
    return generation


def _index_store_failure(error: BaseException, index: Path) -> bool:
    """Recognize only private-index I/O failures, never source/identity failures."""
    cause = error.__cause__ if isinstance(error, CoverageUnknown) else error
    if isinstance(error, CoverageUnknown) and isinstance(cause, sqlite3.Error):
        code = getattr(cause, 'sqlite_errorcode', None)
        return type(code) is int and (code & 0xff) in {
            sqlite3.SQLITE_PERM, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
            sqlite3.SQLITE_READONLY, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CORRUPT,
            sqlite3.SQLITE_FULL, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_NOTADB,
        }
    if not isinstance(cause, OSError) or cause.errno not in {
            errno.EACCES, errno.EPERM, errno.ENOSPC, errno.EIO, errno.EROFS, errno.EBUSY}:
        return False
    allowed = {os.path.normcase(os.path.abspath(str(index) + suffix))
               for suffix in ('', '-wal', '-shm', '-journal')}
    names = (cause.filename, cause.filename2)
    if names[0] is None:
        return False
    try:
        return all(name is None or os.path.normcase(os.path.abspath(os.fsdecode(name))) in allowed
                   for name in names)
    except (TypeError, ValueError, OSError):
        return False


def publish_first(run: Path, log: Path, *, follow: bool = False) -> dict:
    run = run.absolute()
    # The Limited launcher has already read and validated both records. Its
    # identity lets the child report a later read failure, never publish ready
    # without independently validating the records.
    expected = _launcher_generation(run) if follow else None
    generation = expected if expected is not None else _read_run_generation(run)
    generation_path = run / "wake-log-generation.json"
    # Each launch has a fresh run directory. Only its first caller may create
    # the index. A repeated call cannot overwrite a result or race the writer.
    directory = run / "wake-index"
    directory.mkdir()
    identity = {"schema": "wd.wake-index-state.v1", "fleet_run_id": run.name,
                "generation": generation, "publisher_pid": os.getpid()}
    stop = run / ("wake-stop-" + hashlib.sha256(run.name.encode()).hexdigest().upper())
    previous = None
    try:
        if expected is not None and _read_run_generation(run) != expected:
            raise ValueError("fleet generation changed since private publisher launch")
        log = log.resolve(strict=True)
        if not log.is_file() or log.is_relative_to(run):
            raise ValueError("expected a canonical log outside the fleet run directory")
        while not follow or not stop.exists():
            if _record(generation_path, 4096).get("generation") != generation:
                raise ValueError("fleet generation changed during publication")
            with _open_log(log) as stream:
                stat = os.fstat(stream.fileno())
                observed = (_file_identity(stream), stat.st_size, stat.st_mtime_ns)
            if observed != previous:
                _write_state(directory, {**identity, "state": "building"})
                try:
                    publication = publish(directory / "index.sqlite", log, generation_path)
                except (CoverageUnknown, OSError, sqlite3.Error) as exc:
                    if not follow or (isinstance(exc, CoverageUnknown) and exc.unindexable_log):
                        raise
                    # Waiting for the rest of a verified partial row is distinct
                    # from other unknown coverage. Neither state exposes a boundary.
                    state = "awaiting_append" if isinstance(exc, IncompleteFinalRow) else "failed"
                    index_failure = _index_store_failure(exc, directory / "index.sqlite")
                    if not isinstance(exc, CoverageUnknown) and not index_failure:
                        raise
                    failed = {**identity, "state": state, "error": str(exc)[:512]}
                    if index_failure:
                        # The run and canonical source must still be the same;
                        # never turn a conflicting source into an index failure.
                        if stop.exists():
                            break
                        if _read_run_generation(run) != generation:
                            raise ValueError("fleet generation changed after index failure")
                        with _open_log(log) as stream:
                            current = os.fstat(stream.fileno())
                            if (_file_identity(stream) != observed[0] or current.st_size != observed[1]
                                    or current.st_mtime_ns != observed[2]):
                                raise ValueError("canonical log identity or extent changed after index failure")
                        if stop.exists():
                            break
                        failed['failure_kind'] = 'index_store_unavailable'
                    _write_state(directory, failed)
                else:
                    if publication.boundary.log.generation != generation:
                        raise ValueError("fleet generation changed during publication")
                    if follow and stop.exists():
                        break
                    ready = {**identity, "state": "ready", "boundary": asdict(publication.boundary)}
                    _write_state(directory, ready)
                    if not follow:
                        return ready
                previous = observed
            time.sleep(0.25)
        stopped = {**identity, "state": "stopped"}
        _write_state(directory, stopped)
        return stopped
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        failed = {**identity, "state": "failed", "error": str(exc)[:512]}
        if isinstance(exc, CoverageUnknown) and exc.unindexable_log:
            failed["failure_kind"] = "unindexable_log"
        _write_state(directory, failed)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-directory", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--follow", action="store_true", help="publish appends until the fleet stop marker")
    args = parser.parse_args()
    try:
        state = publish_first(args.run_directory, args.log, follow=args.follow)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"Wake index publication failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(state, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
