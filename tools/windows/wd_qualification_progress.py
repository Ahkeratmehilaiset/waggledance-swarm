# SPDX-License-Identifier: BUSL-1.1
"""Runner-owned pytest lifecycle hook for Run-WdQualificationSuite.ps1.

Loaded deterministically by exact absolute path via ``--wd-bootstrap-pytest``
before pytest or repo ``sys.path[0]``/``pyproject.toml`` discovery runs, so a
repository-local ``wd_qualification_progress.py`` can never shadow it.

Records genuine pytest session, collection, and per-item start/finish events
plus attested ``plugin_file`` and ``plugin_sha256`` provenance to the
runner-supplied append-only JSONL path in ``WD_QUAL_LIFECYCLE_LOG``.
Stdout/stderr output (dots, words, or chatter) never affects lifecycle state.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, TextIO


_ENV_VAR = "WD_QUAL_LIFECYCLE_LOG"
_BOOTSTRAP_FLAG = "--wd-bootstrap-pytest"


def _resolve_plugin_file() -> str:
    resolved = str(Path(__file__).resolve())
    if resolved.startswith("\\\\?\\"):
        resolved = resolved[4:]
    return resolved


_PLUGIN_FILE: str = _resolve_plugin_file()
_PLUGIN_SHA256: str = hashlib.sha256(Path(_PLUGIN_FILE).read_bytes()).hexdigest()

_STREAM: TextIO | None = None
_SEQ: int = 0
_START_MONO: float = 0.0
_COLLECTION_STARTED: bool = False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _emit(event: str, **fields: Any) -> None:
    global _SEQ
    if _STREAM is None:
        return
    _SEQ += 1
    payload: dict[str, Any] = {
        "event": event,
        "seq": _SEQ,
        "mono_s": round(max(0.0, time.monotonic() - _START_MONO), 6),
        "utc": _utc_now(),
    }
    payload.update(fields)
    _STREAM.write(json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n")
    _STREAM.flush()


def _close_stream() -> None:
    global _STREAM
    if _STREAM is not None:
        try:
            _STREAM.flush()
        finally:
            try:
                _STREAM.close()
            finally:
                _STREAM = None


def pytest_configure(config: Any) -> None:
    global _STREAM, _SEQ, _START_MONO, _COLLECTION_STARTED
    _close_stream()
    _SEQ = 0
    _START_MONO = time.monotonic()
    _COLLECTION_STARTED = False
    # Pop so nested subprocesses or nested pytest invocations never inherit
    # or append to the runner-owned outer lifecycle JSONL.
    raw = os.environ.pop(_ENV_VAR, "").strip()
    if not raw:
        return
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError(f"{_ENV_VAR} must be an absolute path")
    if path.exists() or path.is_symlink():
        raise ValueError(f"{_ENV_VAR} requires a fresh non-symlink target")
    path.parent.mkdir(parents=True, exist_ok=True)
    _STREAM = path.open("x", encoding="utf-8", newline="\n")
    _emit(
        "configure",
        pid=os.getpid(),
        plugin_file=_PLUGIN_FILE,
        plugin_sha256=_PLUGIN_SHA256,
    )


def pytest_sessionstart(session: Any) -> None:
    global _COLLECTION_STARTED
    _emit("session_start")
    if not _COLLECTION_STARTED:
        _COLLECTION_STARTED = True
        _emit("collection_start")


def pytest_collection_finish(session: Any) -> None:
    items = getattr(session, "items", None)
    count = len(items) if items is not None else 0
    _emit("collection_finish", items=count)


def pytest_runtest_logstart(nodeid: str, location: Any) -> None:
    _emit("item_start", nodeid=str(nodeid))


def pytest_runtest_logfinish(nodeid: str, location: Any) -> None:
    _emit("item_finish", nodeid=str(nodeid))


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    try:
        status_int = int(exitstatus)
    except (TypeError, ValueError):
        status_int = -1
    _emit("session_finish", exitstatus=status_int)


def pytest_unconfigure(config: Any) -> None:
    _close_stream()


def _bootstrap_pytest(argv: list[str]) -> int:
    if not argv or argv[0] != _BOOTSTRAP_FLAG:
        raise SystemExit(
            f"wd_qualification_progress.py requires {_BOOTSTRAP_FLAG} when executed directly"
        )
    pytest_args = list(argv[1:])
    plugin_dir = os.path.normcase(os.path.abspath(os.path.dirname(_PLUGIN_FILE)))
    cwd = os.getcwd()
    if sys.path and os.path.normcase(os.path.abspath(sys.path[0])) == plugin_dir:
        sys.path[0] = cwd
    elif not sys.path or os.path.normcase(os.path.abspath(sys.path[0])) != os.path.normcase(os.path.abspath(cwd)):
        sys.path.insert(0, cwd)

    spec = importlib.util.spec_from_file_location("wd_qualification_progress", _PLUGIN_FILE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load lifecycle plugin spec from {_PLUGIN_FILE}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["wd_qualification_progress"] = module
    spec.loader.exec_module(module)

    sys.argv = ["pytest", *pytest_args]
    import pytest

    result = pytest.console_main()
    return 0 if result is None else int(result)


if __name__ == "__main__":
    raise SystemExit(_bootstrap_pytest(sys.argv[1:]))
