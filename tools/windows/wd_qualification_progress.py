# SPDX-License-Identifier: BUSL-1.1
"""Runner-owned pytest lifecycle hook for Run-WdQualificationSuite.ps1.

Records genuine pytest session, collection, and per-item start/finish events
to the runner-supplied append-only JSONL path in ``WD_QUAL_LIFECYCLE_LOG``.
Stdout/stderr output (dots, words, or chatter) never affects lifecycle state.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from typing import Any, TextIO


_ENV_VAR = "WD_QUAL_LIFECYCLE_LOG"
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
    raw = os.environ.get(_ENV_VAR, "").strip()
    if not raw:
        return
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError(f"{_ENV_VAR} must be an absolute path")
    if path.exists() and path.is_symlink():
        raise ValueError(f"{_ENV_VAR} refuses symlink target")
    path.parent.mkdir(parents=True, exist_ok=True)
    _STREAM = path.open("a", encoding="utf-8", newline="\n")
    _emit("configure", pid=os.getpid())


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
