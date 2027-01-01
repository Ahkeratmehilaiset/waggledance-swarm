# SPDX-License-Identifier: Apache-2.0
"""Focused AppendV1 tests for the direct Python bridge writer."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

import pytest

import tools.bridge_event_writer as bridge_writer
from tools.bridge_event_writer import (
    APPEND_MUTEX_NAME,
    APPEND_MUTEX_TIMEOUT_MS,
    QUEUE_PUBLICATION_MUTEX_NAME,
    QUEUE_PUBLICATION_MUTEX_TIMEOUT_MS,
    CHECKPOINT_SUFFIX,
    BridgeEventWriteError,
    V1_EVENT_TYPES,
    WindowsAppendV1Backend,
    _PortableTestBackend,
    _checkpoint_bytes,
    write_bridge_event,
)
from waggledance.core.bridge_event_schema import KNOWN_EVENT_TYPES, validate_event

_PRODUCTION_APPEND_MUTEX_NAME = APPEND_MUTEX_NAME
_PRODUCTION_QUEUE_MUTEX_NAME = QUEUE_PUBLICATION_MUTEX_NAME


@pytest.fixture(autouse=True)
def _isolate_all_writer_mutex_names(monkeypatch):
    """Even early junction-rejection paths acquire native publication locks."""
    prefix = "Local\\WdWriterTest-" + uuid.uuid4().hex + "-"
    for symbol, suffix in (
        ("APPEND_MUTEX_NAME", "AppendV1"),
        ("QUEUE_PUBLICATION_MUTEX_NAME", "AcceptedQueuePublicationV1"),
    ):
        monkeypatch.setattr(bridge_writer, symbol, prefix + suffix)
        # Fake backend assertions must observe the same per-test names.
        monkeypatch.setitem(globals(), symbol, prefix + suffix)


def _event(index: int = 1, *, agent: str = "codex") -> dict[str, object]:
    return {
        "ts_utc": f"2026-07-20T12:00:{index:02d}Z",
        "agent": agent,
        "type": "message",
        "task_id": f"python-append-v1-{index}",
        "status": "note",
        "severity": "",
        "to": "claude",
        "message": f"strict UTF-8 handoff {index}: ääkkönen",
        "paths": [],
        "write_scope": [],
        "run_id": "",
        "pid": 1234,
        "cwd": "C:\\Python\\project2",
        "payload": {"index": index},
    }


def _canonical(root: Path) -> Path:
    return root / "shared" / "events.jsonl"


MODERN_ENVELOPE = {
    "agent": "codex", "agent_uuid": "11111111-2222-3333-4444-555555555555",
    "session_id": "current", "run_id": "current", "task_id": "fixture/task",
    "request_id": "request-1", "request_digest": "a" * 64,
    "expected_responders": {"claude": {"session_id": "peer"}},
    "in_reply_to_request_id": "request-0", "in_reply_to_request_digest": "b" * 64,
    "in_reply_to_requester": {"agent": "claude", "session_id": "peer"},
}


@pytest.mark.parametrize("key", MODERN_ENVELOPE)
@pytest.mark.parametrize("payload_only", [False, True])
def test_python_writer_rejects_modern_envelope_poisoning(key, payload_only):
    event = {**_event(), **MODERN_ENVELOPE}
    event["payload"] = {key: event[key] if payload_only else "different"}
    if payload_only:
        del event[key]
    with pytest.raises(ValueError, match="payload contract field"):
        validate_event(event)
    # Replay admission may reject missing mandatory fields even earlier.
    with pytest.raises(BridgeEventWriteError):
        bridge_writer._event_row_bytes(event)


@pytest.mark.parametrize("key", MODERN_ENVELOPE)
def test_python_writer_accepts_matching_envelope_copy_and_nested_observation(key):
    event = {**_event(), **MODERN_ENVELOPE}
    event["payload"] = {key: event[key], "result": {"session_id": "observed-peer"}, "nonce": "legacy-nonce"}
    assert json.loads(bridge_writer._event_row_bytes(event))["payload"] == event["payload"]


@pytest.mark.parametrize("key", MODERN_ENVELOPE)
@pytest.mark.parametrize("location", ["payload", "envelope"])
@pytest.mark.parametrize("matching", [False, True])
def test_python_writer_rejects_case_variant_contract_keys(key, location, matching):
    event = {**_event(), **MODERN_ENVELOPE}
    event["payload"] = {}
    destination = event["payload"] if location == "payload" else event
    destination[key.upper()] = event[key] if matching else "poisoned"
    with pytest.raises(BridgeEventWriteError):
        bridge_writer._event_row_bytes(event)


def _rows(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _event_bytes(index: int = 1, *, agent: str = "codex") -> bytes:
    return (
        json.dumps(
            _event(index, agent=agent),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=False,
        )
        + "\n"
    ).encode("utf-8")


def _accepted_files(root: Path, state: str) -> list[Path]:
    return list((root / "spool" / "accepted-v1" / state).glob("bridge-wal-v1-*.jsonl"))


def test_lexical_guard_refuses_custom_target_before_creation(tmp_path: Path) -> None:
    root = tmp_path / "bridge-never-created"
    custom = tmp_path / "custom-events.jsonl"

    with pytest.raises(BridgeEventWriteError, match="non-canonical"):
        write_bridge_event(
            bridge_root=root,
            events_path=custom,
            event=_event(),
            backend=_PortableTestBackend(),
        )

    assert not root.exists()
    assert not custom.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows junction semantics required")
def test_windows_writer_rejects_accepted_queue_spool_junction(
    tmp_path: Path,
) -> None:
    powershell = shutil.which("powershell.exe")
    if powershell is None:
        pytest.skip("Windows PowerShell is required to create a test junction")
    root = tmp_path / "bridge"
    outside = tmp_path / "outside-spool"
    root.mkdir()
    outside.mkdir()
    environment = os.environ.copy()
    environment["WD_TEST_QUEUE_LINK"] = os.fspath(root / "spool")
    environment["WD_TEST_QUEUE_TARGET"] = os.fspath(outside)
    subprocess.run(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "New-Item -ItemType Junction -Path $env:WD_TEST_QUEUE_LINK "
            "-Target $env:WD_TEST_QUEUE_TARGET | Out-Null",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )

    with pytest.raises(BridgeEventWriteError, match="reparse point"):
        write_bridge_event(bridge_root=root, event=_event())

    assert list(outside.iterdir()) == []
    assert not _canonical(root).exists()

    ancestor_container = tmp_path / "ancestor-container"
    ancestor_outside = tmp_path / "ancestor-outside"
    ancestor_container.mkdir()
    ancestor_outside.mkdir()
    ancestor_link = ancestor_container / "parent-link"
    environment["WD_TEST_QUEUE_LINK"] = os.fspath(ancestor_link)
    environment["WD_TEST_QUEUE_TARGET"] = os.fspath(ancestor_outside)
    subprocess.run(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "New-Item -ItemType Junction -Path $env:WD_TEST_QUEUE_LINK "
            "-Target $env:WD_TEST_QUEUE_TARGET | Out-Null",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )
    missing_root = ancestor_link / "missing-bridge"

    with pytest.raises(BridgeEventWriteError, match="reparse point"):
        write_bridge_event(bridge_root=missing_root, event=_event(2))

    assert not (ancestor_outside / "missing-bridge").exists()


@pytest.mark.skipif(os.name == "nt", reason="portable symlink coverage runs off Windows")
def test_injected_writer_queues_without_following_canonical_parent_symlink(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"
    outside = tmp_path / "outside-shared"
    root.mkdir()
    outside.mkdir()
    (root / "shared").symlink_to(outside, target_is_directory=True)

    with pytest.warns(RuntimeWarning, match="symbolic link"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            write_sidecars=False,
            backend=_PortableTestBackend(),
        )

    assert result.delivery_status == "queued"
    assert result.canonical_durable is False
    assert result.retained_wal_sha256 == hashlib.sha256(_event_bytes()).hexdigest()
    assert result.retained_wal_path is not None
    assert result.retained_wal_path.read_bytes() == _event_bytes()
    assert result.retained_wal_path.parent == root / "spool" / "accepted-v1" / "ready"
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows junction semantics required")
def test_windows_writer_queues_without_following_shared_junction(
    tmp_path: Path,
) -> None:
    powershell = shutil.which("powershell.exe")
    if powershell is None:
        pytest.skip("Windows PowerShell is required to create a test junction")
    root = tmp_path / "bridge"
    outside = tmp_path / "outside-shared"
    root.mkdir()
    outside.mkdir()
    environment = os.environ.copy()
    environment["WD_TEST_QUEUE_LINK"] = os.fspath(root / "shared")
    environment["WD_TEST_QUEUE_TARGET"] = os.fspath(outside)
    subprocess.run(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "New-Item -ItemType Junction -Path $env:WD_TEST_QUEUE_LINK "
            "-Target $env:WD_TEST_QUEUE_TARGET | Out-Null",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )

    with pytest.warns(RuntimeWarning, match="reparse point"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            write_sidecars=False,
        )

    assert result.delivery_status == "queued"
    assert result.canonical_durable is False
    assert result.retained_wal_sha256 == hashlib.sha256(_event_bytes()).hexdigest()
    assert result.retained_wal_path is not None
    assert result.retained_wal_path.read_bytes() == _event_bytes()
    assert result.retained_wal_path.parent == root / "spool" / "accepted-v1" / "ready"
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize(
    ("case", "updates", "missing"),
    [
        ("invalid-agent", {"agent": "Codex"}, None),
        ("unknown-type", {"type": "custom"}, None),
        ("non-string-type", {"type": 7}, None),
        ("non-string-agent", {"agent": 7}, None),
        ("non-string-task-id", {"task_id": None}, None),
        ("non-string-status", {"status": []}, None),
        ("missing-agent", {}, "agent"),
        ("missing-type", {}, "type"),
        ("missing-task-id", {}, "task_id"),
        ("missing-status", {}, "status"),
    ],
)
def test_invalid_replayer_shape_refuses_before_root_or_wal_creation(
    tmp_path: Path,
    case: str,
    updates: dict[str, object],
    missing: str | None,
) -> None:
    del case
    root = tmp_path / "bridge-never-created"
    event = _event()
    event.update(updates)
    if missing is not None:
        event.pop(missing)

    with pytest.raises(BridgeEventWriteError):
        write_bridge_event(
            bridge_root=root,
            event=event,
            backend=_PortableTestBackend(),
        )

    assert not root.exists()
    assert not _canonical(root).exists()


def test_writer_and_schema_event_type_sets_are_in_exact_parity() -> None:
    assert V1_EVENT_TYPES == KNOWN_EVENT_TYPES


def test_python_writer_runs_full_schema_before_wal_creation(tmp_path: Path) -> None:
    root = tmp_path / "bridge-never-created"
    event = _event()
    event.update(
        agent="grok-scout-1",
        type="message",
        status="grok_response",
        to="codex-lead-1",
        payload={},
    )

    with pytest.raises(BridgeEventWriteError, match="grok freshness proof"):
        write_bridge_event(
            bridge_root=root,
            event=event,
            backend=_PortableTestBackend(),
        )

    assert not root.exists()


@pytest.mark.parametrize("event_type", ["triage_disposition", "consumer_tick"])
def test_python_writer_accepts_new_validated_types(
    tmp_path: Path,
    event_type: str,
) -> None:
    root = tmp_path / "bridge"
    event = _event()
    event["type"] = event_type
    if event_type == "triage_disposition":
        event["status"] = "recorded"
        event["payload"] = {
            "disposition": "ack_dispatch",
            "target_event_id": "event:1",
        }
    else:
        event["status"] = "started"

    result = write_bridge_event(
        bridge_root=root,
        event=event,
        backend=_PortableTestBackend(),
    )

    assert result.canonical_durable is True
    assert _rows(_canonical(root))[0]["type"] == event_type


@pytest.mark.skipif(os.name == "nt", reason="production backend is supported on Windows")
def test_production_backend_fails_closed_off_windows_before_creation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge-never-created"

    with pytest.raises(BridgeEventWriteError, match="require Windows"):
        write_bridge_event(bridge_root=root, event=_event())

    assert not root.exists()


class _WalObservationBackend(_PortableTestBackend):
    saw_publication_fence_before_pending = False
    saw_durable_pending_before_wait = False

    def acquire_mutex(self, name: str, timeout_ms: int):
        if name == QUEUE_PUBLICATION_MUTEX_NAME:
            assert _accepted_files(self._root, "pending") == []
            self.saw_publication_fence_before_pending = True
        elif name == APPEND_MUTEX_NAME and not self.saw_durable_pending_before_wait:
            pending = _accepted_files(self._root, "pending")
            assert len(pending) == 1
            assert pending[0].read_bytes() == _event_bytes()
            self.saw_durable_pending_before_wait = True
        return super().acquire_mutex(name, timeout_ms)


@pytest.mark.parametrize("wait_result, acquired, abandoned", [
    (WindowsAppendV1Backend.WAIT_OBJECT_0, True, False),
    (WindowsAppendV1Backend.WAIT_ABANDONED, True, True),
    (WindowsAppendV1Backend.WAIT_TIMEOUT, False, False),
])
def test_windows_mutex_requests_only_wait_and_release_rights(
    wait_result: int, acquired: bool, abandoned: bool, monkeypatch,
) -> None:
    class Kernel:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        def CreateMutexExW(self, attributes, name, flags, access):
            self.calls.append(("create", attributes, name, flags, access))
            return 123

        def WaitForSingleObject(self, handle, timeout):
            self.calls.append(("wait", handle, timeout))
            return wait_result

        def CloseHandle(self, handle):
            self.calls.append(("close", handle))
            return True

    backend = WindowsAppendV1Backend.__new__(WindowsAppendV1Backend)
    backend._supported = True
    backend._kernel32 = Kernel()
    monkeypatch.setattr(
        bridge_writer, "create_bridge_named_mutex",
        lambda name, *, kernel32: kernel32.CreateMutexExW(None, name, 0, 0x00100001),
    )
    mutex = backend.acquire_mutex(r"Global\WaggleDanceBridgeMutexUnitUnique", 1234)
    assert (mutex.acquired, mutex.abandoned) == (acquired, abandoned)
    mutex.close()
    assert backend._kernel32.calls == [
        ("create", None, r"Global\WaggleDanceBridgeMutexUnitUnique", 0, 0x00100001),
        ("wait", 123, 1234),
        ("close", 123),
    ]


@pytest.mark.parametrize("wait_result", [WindowsAppendV1Backend.WAIT_FAILED, 0x12345678])
def test_windows_mutex_closes_handle_on_wait_error(wait_result: int, monkeypatch) -> None:
    class Kernel:
        def __init__(self) -> None:
            self.closed: list[int] = []

        def CreateMutexExW(self, attributes, name, flags, access):
            return 456

        def WaitForSingleObject(self, handle, timeout):
            return wait_result

        def CloseHandle(self, handle):
            self.closed.append(handle)
            return True

    backend = WindowsAppendV1Backend.__new__(WindowsAppendV1Backend)
    backend._supported = True
    backend._kernel32 = Kernel()
    monkeypatch.setattr(
        bridge_writer, "create_bridge_named_mutex",
        lambda name, *, kernel32: kernel32.CreateMutexExW(None, name, 0, 0x00100001),
    )

    def raise_error(operation, path):
        # The backend is a fake on Linux, where ctypes has no Win32 error API.
        raise OSError(5, operation)

    backend._raise_last_error = raise_error
    with pytest.raises(OSError):
        backend.acquire_mutex("unique-test-mutex", 0)
    assert backend._kernel32.closed == [456]


def test_windows_mutex_creation_error_does_not_wait_or_close(monkeypatch) -> None:
    class Kernel:
        def CreateMutexExW(self, attributes, name, flags, access):
            return 0

        def WaitForSingleObject(self, handle, timeout):
            pytest.fail("failed creation must not wait")

        def CloseHandle(self, handle):
            pytest.fail("failed creation has no handle to close")

    backend = WindowsAppendV1Backend.__new__(WindowsAppendV1Backend)
    backend._supported = True
    backend._kernel32 = Kernel()
    def denied(name, *, kernel32):
        assert kernel32.CreateMutexExW(None, name, 0, 0x00100001) == 0
        raise OSError("CreateMutexExW")
    monkeypatch.setattr(bridge_writer, "create_bridge_named_mutex", denied)
    with pytest.raises(OSError, match="CreateMutexExW"):
        backend.acquire_mutex("unique-test-mutex", 0)


@pytest.mark.skipif(os.name != "nt", reason="requires real Win32 named mutexes")
def test_windows_mutex_reopens_existing_unique_name() -> None:
    backend = WindowsAppendV1Backend()
    name = rf"Local\WaggleDanceBridgeMutexTest-{uuid.uuid4().hex}"
    first = backend.acquire_mutex(name, 0)
    try:
        assert first.acquired and not first.abandoned
        second = backend.acquire_mutex(name, 0)
        try:
            assert second.acquired and not second.abandoned
        finally:
            second.release()
            second.close()
    finally:
        first.release()
        first.close()


class _AcceptedPublishObservationBackend(_PortableTestBackend):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.accepted_publications: list[tuple[bool, bool]] = []

    def move(
        self,
        source: Path,
        destination: Path,
        *,
        replace: bool,
        write_through: bool,
    ) -> None:
        if destination.parent.name == "ready":
            self.accepted_publications.append((replace, write_through))
        super().move(
            source,
            destination,
            replace=replace,
            write_through=write_through,
        )


def test_pending_wal_is_durable_before_wait_and_clean_success_removes_it(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"
    backend = _WalObservationBackend()
    backend._root = root

    result = write_bridge_event(
        bridge_root=root,
        event=_event(),
        backend=backend,
    )

    assert backend.saw_publication_fence_before_pending is True
    assert backend.saw_durable_pending_before_wait is True
    assert backend.mutex_requests == [
        (
            QUEUE_PUBLICATION_MUTEX_NAME,
            QUEUE_PUBLICATION_MUTEX_TIMEOUT_MS,
        ),
        (APPEND_MUTEX_NAME, APPEND_MUTEX_TIMEOUT_MS),
        (APPEND_MUTEX_NAME, APPEND_MUTEX_TIMEOUT_MS),
    ]
    assert _PRODUCTION_QUEUE_MUTEX_NAME == (
        r"Global\WaggleDanceBridgeAcceptedQueuePublicationV1"
    )
    assert QUEUE_PUBLICATION_MUTEX_TIMEOUT_MS == 10_000
    assert _PRODUCTION_APPEND_MUTEX_NAME == r"Global\WaggleDanceBridgeAppendV1"
    assert APPEND_MUTEX_TIMEOUT_MS == 10_000
    assert result.delivery_status == "canonical"
    assert result.canonical_durable is True
    assert result.checkpoint_advanced is True
    assert result.retained_wal_path is None
    assert result.retained_wal_sha256 is None
    assert _accepted_files(root, "pending") == []
    assert _accepted_files(root, "ready") == []
    assert _rows(_canonical(root)) == [_event()]
    raw = _canonical(root).read_bytes()
    assert raw.endswith(b"\n")
    assert b"\r" not in raw
    assert "ääkkönen".encode() in raw
    outbox = root / "outbox" / "codex" / "2026-07-20.jsonl"
    assert not Path(os.fspath(outbox) + CHECKPOINT_SUFFIX).exists()


@pytest.mark.parametrize("outcome", ["error", "timeout", "abandoned"])
def test_publication_fence_failure_precedes_wal_acceptance(
    tmp_path: Path,
    outcome: str,
) -> None:
    root = tmp_path / "bridge"
    backend = _PortableTestBackend(mutex_outcomes=[outcome])

    with pytest.raises(
        BridgeEventWriteError,
        match="accepted queue publication fence",
    ):
        write_bridge_event(bridge_root=root, event=_event(), backend=backend)

    assert not root.exists()
    assert backend.mutex_requests == [
        (
            QUEUE_PUBLICATION_MUTEX_NAME,
            QUEUE_PUBLICATION_MUTEX_TIMEOUT_MS,
        )
    ]


@pytest.mark.parametrize("outcome", ["error", "timeout", "abandoned"])
def test_unclean_mutex_returns_verified_queued_delivery_without_sidecars(
    tmp_path: Path,
    outcome: str,
) -> None:
    root = tmp_path / "bridge"
    backend = _AcceptedPublishObservationBackend(
        mutex_outcomes=["clean", outcome]
    )

    with pytest.warns(RuntimeWarning, match="accepted into the durable replay queue"):
        result = write_bridge_event(bridge_root=root, event=_event(), backend=backend)

    assert not _canonical(root).exists()
    assert not (root / "shared").exists()
    assert result.delivery_status == "queued"
    assert result.canonical_durable is False
    assert result.checkpoint_advanced is False
    assert result.retained_wal_path is not None
    assert result.retained_wal_path.parent == root / "spool" / "accepted-v1" / "ready"
    assert re.fullmatch(r"bridge-wal-v1-[0-9a-f]{32}\.jsonl", result.retained_wal_path.name)
    assert result.retained_wal_path.read_bytes() == _event_bytes()
    assert result.retained_wal_sha256 == hashlib.sha256(_event_bytes()).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", result.retained_wal_sha256)
    assert result.outbox_written is False
    assert result.last_file_written is False
    assert not (root / "outbox").exists()
    assert not (root / "shared" / "last_codex.json").exists()
    assert _accepted_files(root, "pending") == []
    assert _accepted_files(root, "ready") == [result.retained_wal_path]
    marker = result.retained_wal_path.parent / (
        f".{result.retained_wal_path.name}.pending-recovery-blocked"
    )
    marker_record = json.loads(marker.read_text("utf-8"))
    assert marker_record["wal_leaf"] == result.retained_wal_path.name
    assert marker_record["expected_sha256"] == result.retained_wal_sha256
    assert backend.accepted_publications == [(False, True), (False, True)]
    if outcome == "abandoned":
        assert any("dirty ownership" in warning for warning in result.warning_messages)


def test_checkpoint_has_exact_order_schema_decimal_lengths_identity_and_tail_sha(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"
    backend = _PortableTestBackend()

    write_bridge_event(
        bridge_root=root,
        event=_event(),
        write_sidecars=False,
        backend=backend,
    )

    events = _canonical(root)
    checkpoint = Path(os.fspath(events) + CHECKPOINT_SUFFIX)
    payload = checkpoint.read_bytes()
    parsed = json.loads(payload)
    assert list(parsed) == [
        "schema",
        "version",
        "file_identity",
        "validated_length",
        "tail_anchor_length",
        "tail_anchor_sha256",
    ]
    assert parsed["schema"] == "waggledance.bridge.append-v1-validation"
    assert parsed["version"] == 1
    assert parsed["file_identity"].startswith("test-file-id-v1:")
    assert parsed["validated_length"] == str(events.stat().st_size)
    assert parsed["tail_anchor_length"] == str(min(4096, events.stat().st_size))
    assert len(parsed["tail_anchor_sha256"]) == 64
    assert payload == _checkpoint_bytes(
        file_identity=parsed["file_identity"],
        length=int(parsed["validated_length"]),
        anchor_length=int(parsed["tail_anchor_length"]),
        anchor_sha256=parsed["tail_anchor_sha256"],
    )


def test_corrupt_checkpoint_forces_full_scan_then_is_replaced(tmp_path: Path) -> None:
    root = tmp_path / "bridge"
    backend = _PortableTestBackend()
    write_bridge_event(
        bridge_root=root,
        event=_event(1),
        write_sidecars=False,
        backend=backend,
    )
    checkpoint = Path(os.fspath(_canonical(root)) + CHECKPOINT_SUFFIX)
    checkpoint.write_bytes(b'{"schema":"forged"}\n')

    write_bridge_event(
        bridge_root=root,
        event=_event(2),
        write_sidecars=False,
        backend=backend,
    )

    assert _rows(_canonical(root)) == [_event(1), _event(2)]
    parsed = json.loads(checkpoint.read_bytes())
    assert parsed["validated_length"] == str(_canonical(root).stat().st_size)


def _encode_checkpoint_object(value: dict[str, object]) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=False)
        + "\n"
    ).encode("utf-8")


def _mutated_checkpoint(kind: str, exact: bytes) -> bytes:
    checkpoint = json.loads(exact)
    if kind == "duplicate-key":
        return exact.replace(
            b'{"schema":',
            b'{"schema":"duplicate","schema":',
            1,
        )
    if kind == "order":
        return _encode_checkpoint_object(
            {
                "version": checkpoint["version"],
                "schema": checkpoint["schema"],
                "file_identity": checkpoint["file_identity"],
                "validated_length": checkpoint["validated_length"],
                "tail_anchor_length": checkpoint["tail_anchor_length"],
                "tail_anchor_sha256": checkpoint["tail_anchor_sha256"],
            }
        )
    if kind == "key-case":
        checkpoint["Schema"] = checkpoint.pop("schema")
        return _encode_checkpoint_object(checkpoint)
    if kind == "wrong-type":
        checkpoint["validated_length"] = int(checkpoint["validated_length"])
        return _encode_checkpoint_object(checkpoint)
    if kind == "trailing-byte":
        return exact + b"x"
    if kind == "stale-identity":
        checkpoint["file_identity"] = "test-file-id-v1:stale:identity"
        return _encode_checkpoint_object(checkpoint)
    if kind == "stale-length":
        checkpoint["validated_length"] = str(int(checkpoint["validated_length"]) + 1)
        return _encode_checkpoint_object(checkpoint)
    if kind == "stale-tail":
        checkpoint["tail_anchor_sha256"] = "0" * 64
        return _encode_checkpoint_object(checkpoint)
    raise AssertionError(f"unknown checkpoint mutation: {kind}")


@pytest.mark.parametrize(
    "kind",
    [
        "duplicate-key",
        "order",
        "key-case",
        "wrong-type",
        "trailing-byte",
        "stale-identity",
        "stale-length",
        "stale-tail",
    ],
)
def test_invalid_checkpoint_corpus_forces_exactly_one_full_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    root = tmp_path / kind
    backend = _PortableTestBackend()
    write_bridge_event(
        bridge_root=root,
        event=_event(1),
        write_sidecars=False,
        backend=backend,
    )
    checkpoint_path = Path(os.fspath(_canonical(root)) + CHECKPOINT_SUFFIX)
    checkpoint_path.write_bytes(_mutated_checkpoint(kind, checkpoint_path.read_bytes()))

    full_scans: list[Path] = []
    original = bridge_writer._assert_strict_utf8_target

    def instrumented_full_scan(stream, path: Path, length: int) -> None:
        full_scans.append(path)
        original(stream, path, length)

    monkeypatch.setattr(
        bridge_writer,
        "_assert_strict_utf8_target",
        instrumented_full_scan,
    )

    write_bridge_event(
        bridge_root=root,
        event=_event(2),
        write_sidecars=False,
        backend=backend,
    )

    assert full_scans == [_canonical(root)]
    assert _rows(_canonical(root)) == [_event(1), _event(2)]


def test_exact_checkpoint_performs_zero_full_scans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "exact"
    backend = _PortableTestBackend()
    write_bridge_event(
        bridge_root=root,
        event=_event(1),
        write_sidecars=False,
        backend=backend,
    )

    def refuse_full_scan(*_args, **_kwargs) -> None:
        raise AssertionError("exact checkpoint unexpectedly fell back to full scan")

    monkeypatch.setattr(
        bridge_writer,
        "_assert_strict_utf8_target",
        refuse_full_scan,
    )
    write_bridge_event(
        bridge_root=root,
        event=_event(2),
        write_sidecars=False,
        backend=backend,
    )

    assert _rows(_canonical(root)) == [_event(1), _event(2)]


def test_full_scan_refuses_invalid_utf8_and_preserves_canonical(tmp_path: Path) -> None:
    root = tmp_path / "bridge"
    events = _canonical(root)
    events.parent.mkdir(parents=True)
    original = b'{"old":"\xff"}\n'
    events.write_bytes(original)

    with pytest.warns(RuntimeWarning, match="accepted into the durable replay queue"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            backend=_PortableTestBackend(),
        )

    assert events.read_bytes() == original
    assert result.delivery_status == "queued"
    assert result.canonical_durable is False
    assert result.retained_wal_path is not None
    assert result.retained_wal_path.read_bytes() == _event_bytes()
    assert result.retained_wal_sha256 == hashlib.sha256(_event_bytes()).hexdigest()
    assert result.outbox_written is False
    assert result.last_file_written is False
    assert not (root / "outbox").exists()
    assert not (root / "shared" / "last_codex.json").exists()


class _PartialFailureFile:
    def __init__(self, inner) -> None:
        self._inner = inner
        self.path = inner.path
        self._failed = False

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def write_at(self, offset: int, payload: bytes) -> None:
        if not self._failed:
            self._failed = True
            self._inner.write_at(offset, payload[: max(1, len(payload) // 3)])
            raise OSError("simulated partial canonical write")
        self._inner.write_at(offset, payload)


class _PartialFailureBackend(_PortableTestBackend):
    def open_or_create_shared_read(self, path: Path):
        return _PartialFailureFile(super().open_or_create_shared_read(path))


def test_preflush_partial_append_rolls_back_and_returns_queued_delivery(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"

    with pytest.warns(RuntimeWarning, match="accepted into the durable replay queue"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            backend=_PartialFailureBackend(),
        )

    assert _canonical(root).read_bytes() == b""
    assert result.delivery_status == "queued"
    assert result.canonical_durable is False
    assert result.checkpoint_advanced is False
    assert result.retained_wal_path is not None
    assert result.retained_wal_path.read_bytes() == _event_bytes()
    assert result.retained_wal_sha256 == hashlib.sha256(_event_bytes()).hexdigest()
    assert result.outbox_written is False
    assert result.last_file_written is False
    assert not (root / "outbox").exists()
    assert not (root / "shared" / "last_codex.json").exists()


class _RollbackFailureFile(_PartialFailureFile):
    def truncate(self, length: int) -> None:
        raise OSError("simulated rollback failure")


class _RollbackFailureBackend(_PortableTestBackend):
    def open_or_create_shared_read(self, path: Path):
        return _RollbackFailureFile(super().open_or_create_shared_read(path))


def test_append_rollback_uncertainty_returns_recovery_queued_delivery(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"

    with pytest.warns(RuntimeWarning, match="accepted into the durable replay queue"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            backend=_RollbackFailureBackend(),
        )

    assert result.delivery_status == "queued"
    assert result.canonical_durable is False
    assert result.retained_wal_path is not None
    assert result.retained_wal_path.parent == root / "spool" / "accepted-v1" / "ready"
    assert result.retained_wal_path.read_bytes() == _event_bytes()
    assert result.retained_wal_sha256 == hashlib.sha256(_event_bytes()).hexdigest()
    assert any("ROLLBACK FAILED" in warning for warning in result.warning_messages)
    assert _accepted_files(root, "pending") == []
    assert not (root / "outbox").exists()
    assert not (root / "shared" / "last_codex.json").exists()


class _AcceptedPublicationUncertaintyBackend(_PortableTestBackend):
    def __init__(self, mode: str) -> None:
        super().__init__(mutex_outcomes=["clean", "timeout"])
        self.mode = mode

    def move(
        self,
        source: Path,
        destination: Path,
        *,
        replace: bool,
        write_through: bool,
    ) -> None:
        if (
            destination.parent.name == "ready"
            and destination.name.startswith("bridge-wal-v1-")
            and self.mode == "promotion"
        ):
            raise OSError("simulated accepted WAL promotion failure")
        super().move(
            source,
            destination,
            replace=replace,
            write_through=write_through,
        )

def test_ready_publication_failure_returns_accepted_pending_queue(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"

    with pytest.warns(RuntimeWarning, match="accepted into the durable replay queue"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            backend=_AcceptedPublicationUncertaintyBackend("promotion"),
        )

    assert result.delivery_status == "queued"
    assert result.canonical_durable is False
    assert result.retained_wal_path is not None
    assert result.retained_wal_path.parent.name == "pending"
    assert result.retained_wal_path.read_bytes() == _event_bytes()
    assert result.retained_wal_sha256 == hashlib.sha256(_event_bytes()).hexdigest()
    assert not _canonical(root).exists()
    assert not (root / "shared").exists()
    assert not (root / "outbox").exists()
    assert not (root / "shared" / "last_codex.json").exists()
    assert _accepted_files(root, "ready") == []
    marker = root / "spool" / "accepted-v1" / "ready" / (
        f".{result.retained_wal_path.name}.pending-recovery-blocked"
    )
    assert json.loads(marker.read_text("utf-8"))["expected_sha256"] == (
        result.retained_wal_sha256
    )


class _PendingReadbackMismatchFile:
    def __init__(self, inner) -> None:
        self._inner = inner
        self.path = inner.path

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def read_at(self, offset: int, count: int) -> bytes:
        payload = self._inner.read_at(offset, count)
        return payload[:-1] + b"x" if payload else payload


class _PendingReadbackMismatchBackend(_PortableTestBackend):
    def create_new(self, path: Path, *, hidden: bool):
        return _PendingReadbackMismatchFile(
            super().create_new(path, hidden=hidden)
        )


class _UnexcludablePendingMismatchBackend(_PendingReadbackMismatchBackend):
    def move(
        self,
        source: Path,
        destination: Path,
        *,
        replace: bool,
        write_through: bool,
    ) -> None:
        if source.parent.name == "pending" and destination.parent.name == "quarantine":
            raise OSError("simulated unaccepted quarantine failure")
        super().move(
            source,
            destination,
            replace=replace,
            write_through=write_through,
        )

    def delete(self, path: Path) -> None:
        if path.parent.name == "pending":
            raise OSError("simulated unaccepted delete failure")
        super().delete(path)


def test_unverified_pending_wal_is_excluded_before_hard_error(tmp_path: Path) -> None:
    root = tmp_path / "bridge"

    with pytest.raises(BridgeEventWriteError, match="excluded from automatic replay"):
        write_bridge_event(
            bridge_root=root,
            event=_event(),
            backend=_PendingReadbackMismatchBackend(),
        )

    assert not _canonical(root).exists()
    assert _accepted_files(root, "pending") == []
    assert _accepted_files(root, "ready") == []
    quarantine = root / "spool" / "accepted-v1" / "quarantine"
    assert len(list(quarantine.glob("unaccepted-bridge-wal-v1-*.jsonl"))) == 1


def test_acceptance_unknown_markerless_pending_never_auto_replays(tmp_path: Path) -> None:
    powershell = shutil.which("powershell.exe")
    if powershell is None:
        pytest.skip("Windows PowerShell is required for the accepted queue smoke")
    root = tmp_path / "bridge"

    with pytest.raises(BridgeEventWriteError, match="acceptance is unknown"):
        write_bridge_event(
            bridge_root=root,
            event=_event(),
            backend=_UnexcludablePendingMismatchBackend(),
        )

    pending = _accepted_files(root, "pending")
    assert len(pending) == 1
    marker = root / "spool" / "accepted-v1" / "ready" / (
        f".{pending[0].name}.pending-recovery-blocked"
    )
    assert not marker.exists()
    source_bin = Path(__file__).parents[2] / ".agent-bridge" / "bin"
    isolated_bin = tmp_path / "isolated-bin"
    isolated_bin.mkdir()
    mutex_suffix = hashlib.sha256(os.fspath(tmp_path).encode()).hexdigest()[:16]
    replacements = {
        r"Global\WaggleDanceBridgeAcceptedQueuePublicationV1": (
            rf"Local\WaggleDanceBridgeAcceptedQueuePublicationV1-{mutex_suffix}"
        ),
        r"Global\WaggleDanceBridgeAppendV1": (
            rf"Local\WaggleDanceBridgeAppendV1-{mutex_suffix}"
        ),
        r"Global\WaggleDanceBridgeSingleDrainOwnerV1": (
            rf"Local\WaggleDanceBridgeSingleDrainOwnerV1-{mutex_suffix}"
        ),
        r"Global\WaggleDanceBridgeSpoolReplayV1": (
            rf"Local\WaggleDanceBridgeSpoolReplayV1-{mutex_suffix}"
        ),
    }
    for script_name in (
        "Drain-AcceptedBridgeQueue.ps1",
        "Restore-BridgeSpool.ps1",
    ):
        script_text = (source_bin / script_name).read_text(encoding="utf-8")
        for original, replacement in replacements.items():
            if original in script_text:
                script_text = script_text.replace(original, replacement)
        assert "Global\\WaggleDance" not in script_text, script_name
        assert rf"Local\WaggleDanceBridgeAppendV1-{mutex_suffix}" in script_text
        assert (
            rf"Local\WaggleDanceBridgeAcceptedQueuePublicationV1-{mutex_suffix}"
            in script_text
        )
        if script_name == "Restore-BridgeSpool.ps1":
            assert (
                rf"Local\WaggleDanceBridgeSpoolReplayV1-{mutex_suffix}"
                in script_text
            )
        (isolated_bin / script_name).write_text(script_text, encoding="utf-8")
    shutil.copy2(source_bin / "BridgeNamedMutex.ps1", isolated_bin)
    shutil.copy2(source_bin / "BridgeLogReader.ps1", isolated_bin)
    drain = isolated_bin / "Drain-AcceptedBridgeQueue.ps1"
    completed = subprocess.run(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            os.fspath(drain),
            "-BridgeRoot",
            os.fspath(root),
            "-PendingMinAgeSeconds",
            "0",
            "-ReceiptJson",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    receipt = json.loads(completed.stdout)
    assert receipt["pending_promoted"] == 0
    assert receipt["pending_failed"] == 1
    assert receipt["drained"] == 0
    assert receipt["failed"] == 1
    assert pending[0].is_file()
    assert not _canonical(root).exists()


class _AfterCanonicalCheckpointFailureBackend(_PortableTestBackend):
    def __init__(self) -> None:
        super().__init__()
        self.checkpoint_replacements = 0

    def move(self, source: Path, destination: Path, *, replace: bool, write_through: bool) -> None:
        if destination.name.endswith(CHECKPOINT_SUFFIX):
            self.checkpoint_replacements += 1
            if self.checkpoint_replacements == 2:
                raise OSError("simulated postflush checkpoint failure")
        super().move(
            source,
            destination,
            replace=replace,
            write_through=write_through,
        )


def test_postflush_checkpoint_failure_returns_success_and_retains_wal(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"

    with pytest.warns(RuntimeWarning, match="checkpoint advance failed"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            write_sidecars=False,
            backend=_AfterCanonicalCheckpointFailureBackend(),
        )

    assert result.canonical_durable is True
    assert result.delivery_status == "canonical"
    assert result.checkpoint_advanced is False
    assert result.retained_wal_path is not None
    assert result.retained_wal_path.is_file()
    assert result.retained_wal_path.parent == root / "spool" / "accepted-v1" / "ready"
    assert result.retained_wal_path.read_bytes() == _event_bytes()
    assert result.retained_wal_sha256 == hashlib.sha256(_event_bytes()).hexdigest()
    assert _rows(_canonical(root)) == [_event()]


def test_warning_filter_cannot_turn_postflush_success_into_retryable_failure(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"

    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            write_sidecars=False,
            backend=_AfterCanonicalCheckpointFailureBackend(),
        )

    assert result.canonical_durable is True
    assert result.checkpoint_advanced is False
    assert _rows(_canonical(root)) == [_event()]


class _WalCleanupFailureBackend(_PortableTestBackend):
    def delete(self, path: Path) -> None:
        if path.parent.name == "pending" and path.parent.parent.name == "accepted-v1":
            raise OSError("simulated WAL cleanup failure")
        super().delete(path)


def test_postflush_wal_cleanup_failure_returns_success_and_retains_wal(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"

    with pytest.warns(RuntimeWarning, match="WAL cleanup failed"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            write_sidecars=False,
            backend=_WalCleanupFailureBackend(),
        )

    assert result.canonical_durable is True
    assert result.delivery_status == "canonical"
    assert result.retained_wal_path is not None
    assert result.retained_wal_path.is_file()
    assert result.retained_wal_path.parent == root / "spool" / "accepted-v1" / "ready"
    assert result.retained_wal_path.read_bytes() == _event_bytes()
    assert result.retained_wal_sha256 == hashlib.sha256(_event_bytes()).hexdigest()
    assert _rows(_canonical(root)) == [_event()]


def test_sidecar_uses_fresh_clean_mutex_and_failure_is_best_effort(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"
    backend = _PortableTestBackend(
        mutex_outcomes=["clean", "clean", "abandoned"]
    )

    with pytest.warns(RuntimeWarning, match="auxiliary outbox append was skipped"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            backend=backend,
        )

    assert result.canonical_durable is True
    assert result.outbox_written is False
    assert result.last_file_written is True
    assert backend.mutex_acquisitions == 3
    assert not (root / "outbox").exists()
    assert json.loads((root / "shared" / "last_codex.json").read_text("utf-8")) == _event()


def test_sidecars_can_be_disabled_for_canonical_only_callers(tmp_path: Path) -> None:
    root = tmp_path / "bridge"
    backend = _PortableTestBackend()

    result = write_bridge_event(
        bridge_root=root,
        event=_event(),
        write_sidecars=False,
        backend=backend,
    )

    assert result.outbox_written is False
    assert result.last_file_written is False
    assert backend.mutex_acquisitions == 2
    assert not (root / "outbox").exists()
    assert not (root / "shared" / "last_codex.json").exists()


def test_mutex_release_failure_warns_without_negating_durable_success(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bridge"

    with pytest.warns(RuntimeWarning, match="release failed"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(),
            write_sidecars=False,
            backend=_PortableTestBackend(fail_release=True),
        )

    assert result.canonical_durable is True
    assert _rows(_canonical(root)) == [_event()]


def test_portable_injected_backend_serializes_concurrent_rows(tmp_path: Path) -> None:
    root = tmp_path / "bridge"
    backend = _PortableTestBackend()

    def emit(index: int) -> None:
        write_bridge_event(
            bridge_root=root,
            event=_event(index),
            write_sidecars=False,
            backend=backend,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(emit, range(1, 9)))

    rows = _rows(_canonical(root))
    assert len(rows) == 8
    assert {row["task_id"] for row in rows} == {f"python-append-v1-{i}" for i in range(1, 9)}


@pytest.mark.skipif(os.name != "nt", reason="Windows kernel32 integration probe")
def test_windows_python_and_powershell_writers_handoff_on_same_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        pytest.skip("PowerShell is unavailable")
    root = tmp_path / "bridge"
    prefix = "Local\\WdHandoffTest-" + uuid.uuid4().hex + "-"
    monkeypatch.setattr(bridge_writer, "APPEND_MUTEX_NAME", prefix + "AppendV1")
    monkeypatch.setattr(bridge_writer, "QUEUE_PUBLICATION_MUTEX_NAME", prefix + "AcceptedQueuePublicationV1")
    write_bridge_event(
        bridge_root=root,
        event=_event(1),
        write_sidecars=False,
        backend=WindowsAppendV1Backend(),
    )
    code = tmp_path / "fixture-bin"
    shutil.copytree(Path(__file__).resolve().parents[2] / ".agent-bridge/bin", code)
    for path in code.glob("*.ps1"):
        source = path.read_text(encoding="utf-8-sig")
        if "Global\\WaggleDanceBridge" in source:
            path.write_text(source.replace("Global\\WaggleDanceBridge", prefix), encoding="utf-8-sig")
    script = code / "Write-AgentEvent.ps1"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_BRIDGE_", "WD_BRIDGE_"))}
    env["AGENT_BRIDGE_RUNTIME_ROOT"] = str(root)
    env["AGENT_BRIDGE_TEST_FAIL_ON_FULL_VALIDATION"] = "1"
    completed = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-File",
            str(script),
            "-Agent",
            "codex",
            "-Type",
            "message",
            "-TaskId",
            "powershell-append-v1-handoff",
            "-Status",
            "note",
            "-To",
            "claude",
            "-Message",
            "PowerShell continued the Python-created canonical stream.",
        ],
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr

    def refuse_python_full_scan(*_args, **_kwargs) -> None:
        raise AssertionError("PowerShell checkpoint was not byte-compatible with Python")

    monkeypatch.setattr(
        bridge_writer,
        "_assert_strict_utf8_target",
        refuse_python_full_scan,
    )
    write_bridge_event(
        bridge_root=root,
        event=_event(2),
        write_sidecars=False,
        backend=WindowsAppendV1Backend(),
    )
    rows = _rows(_canonical(root))
    assert [row["task_id"] for row in rows] == [
        "python-append-v1-1",
        "powershell-append-v1-handoff",
        "python-append-v1-2",
    ]


@pytest.mark.skipif(os.name != "nt", reason="Windows hard-link semantics required")
def test_windows_writer_queues_without_mutating_hardlinked_canonical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bridge"
    shared = root / "shared"
    shared.mkdir(parents=True)
    sentinel = tmp_path / "outside-sentinel.jsonl"
    original = _event_bytes(9)
    sentinel.write_bytes(original)
    os.link(sentinel, _canonical(root))
    mutex_suffix = hashlib.sha256(os.fspath(tmp_path).encode()).hexdigest()[:16]
    monkeypatch.setattr(
        bridge_writer,
        "APPEND_MUTEX_NAME",
        rf"Local\WaggleDanceBridgeAppendV1-{mutex_suffix}",
    )
    monkeypatch.setattr(
        bridge_writer,
        "QUEUE_PUBLICATION_MUTEX_NAME",
        rf"Local\WaggleDanceBridgeAcceptedQueuePublicationV1-{mutex_suffix}",
    )

    with pytest.warns(RuntimeWarning, match="plain single-link"):
        result = write_bridge_event(
            bridge_root=root,
            event=_event(10),
            write_sidecars=False,
            backend=WindowsAppendV1Backend(),
        )

    assert result.delivery_status == "queued"
    assert result.canonical_durable is False
    assert any("plain single-link" in item for item in result.warning_messages)
    assert sentinel.read_bytes() == original
    assert _canonical(root).read_bytes() == original
    assert result.retained_wal_path is not None
    assert result.retained_wal_path.is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows kernel32 concurrency probe")
def test_windows_backend_serializes_two_python_writers(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "bridge"
    prefix = "Local\\WdConcurrentWriterTest-" + uuid.uuid4().hex + "-"
    monkeypatch.setattr(bridge_writer, "APPEND_MUTEX_NAME", prefix + "AppendV1")
    monkeypatch.setattr(bridge_writer, "QUEUE_PUBLICATION_MUTEX_NAME", prefix + "AcceptedQueuePublicationV1")

    def emit(index: int) -> None:
        write_bridge_event(
            bridge_root=root,
            event=_event(index),
            write_sidecars=False,
            backend=WindowsAppendV1Backend(),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(emit, [1, 2]))

    rows = _rows(_canonical(root))
    assert {row["task_id"] for row in rows} == {
        "python-append-v1-1",
        "python-append-v1-2",
    }


# --- ASCII object-key guard (2026-10-10 11:54Z fleet read outage) -------------
# BridgeLogReader refuses any decoded object key above 0x7F, so one such row
# blocks every reader. The Python writer refuses it before root/WAL creation,
# with the same contract and refusal text as Write-AgentEvent.ps1 (#1832).
# Named mutant: MUT_PY_READER_ROW_GUARD_DROPPED (the final-row decode keeps no
# reader contract; supersedes MUT_PY_ASCII_KEY_GUARD_DROPPED).

_ASCII_KEY_REFUSAL = "JSON object keys must be ASCII before writing"
_NON_ASCII_KEY_PAYLOADS = {
    "payload_raw": {"pitk\u00e4 er\u00e4": 1},
    "nested_in_array": {"items": [{"ok": 1}, {"E10 Grok-er\u00e4": "x"}]},
    "astral": {"k\U0001F600": 1},
}
_FINNISH_VALUES_PAYLOAD = {
    "summary": 'Grok-er\u00e4 valmis \u2260 "pitk\u00e4": 1',
    "emoji": "\U0001F600",
    "items": ["\u00e4\u00f6", {"note": '\u00e4":'}],
}


def _all_keys(value: object):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _all_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _all_keys(item)


@pytest.mark.parametrize("case", sorted(_NON_ASCII_KEY_PAYLOADS))
def test_python_writer_refuses_non_ascii_object_key_before_root_or_wal(
    tmp_path: Path, case: str
) -> None:
    root = tmp_path / "bridge-never-created"
    event = _event()
    event["payload"] = _NON_ASCII_KEY_PAYLOADS[case]

    with pytest.raises(BridgeEventWriteError, match=_ASCII_KEY_REFUSAL):
        write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    assert not root.exists()


def test_python_writer_refuses_lone_surrogate_key_at_the_strict_utf8_encode(tmp_path: Path) -> None:
    root = tmp_path / "bridge-never-created"
    event = _event()
    event["payload"] = {"k\ud800": 1}

    with pytest.raises(BridgeEventWriteError, match="not strict JSON/UTF-8"):
        write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    assert not root.exists()


def test_python_writer_refuses_non_ascii_top_level_key(tmp_path: Path) -> None:
    root = tmp_path / "bridge-never-created"
    event = _event()
    event["avain\u00e4"] = 1

    with pytest.raises(BridgeEventWriteError, match=_ASCII_KEY_REFUSAL):
        write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    assert not root.exists()


def test_python_writer_keeps_non_ascii_values_and_key_lookalikes(tmp_path: Path) -> None:
    root = tmp_path / "bridge"
    event = _event()
    event["payload"] = _FINNISH_VALUES_PAYLOAD

    write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    row = _rows(_canonical(root))[-1]
    assert row["payload"] == _FINNISH_VALUES_PAYLOAD
    assert all(key.isascii() for key in _all_keys(row))


def test_python_writer_cycle_is_refused_without_hanging(tmp_path: Path) -> None:
    root = tmp_path / "bridge-never-created"
    event = _event()
    cycle: dict[str, object] = {"ok": 1}
    cycle["self"] = cycle
    event["payload"] = cycle

    with pytest.raises(BridgeEventWriteError, match="not strict JSON"):
        write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    assert not root.exists()


def _drop_reader_row_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    # MUT_PY_READER_ROW_GUARD_DROPPED: the final row is decoded with no contract.
    monkeypatch.setattr(bridge_writer, "_decode_reader_row", lambda row: json.loads(row))


def test_mutant_py_reader_row_guard_dropped_lets_the_poison_row_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The refusal tests are discriminating: on this mutant the same row lands.
    _drop_reader_row_guard(monkeypatch)
    root = tmp_path / "bridge"
    event = _event()
    event["payload"] = _NON_ASCII_KEY_PAYLOADS["payload_raw"]

    write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    assert not all(key.isascii() for key in _all_keys(_rows(_canonical(root))[-1]))


def _pinned_engines() -> list[tuple[str, str]]:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    ps5 = os.path.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    engines = [("ps5", ps5)] if os.path.isfile(ps5) else []
    ps7 = shutil.which("pwsh")
    if ps7:
        engines.append(("ps7", ps7))
    return engines


def _fixture_powershell_bin(tmp_path: Path) -> Path:
    code = tmp_path / "fixture-code" / ".agent-bridge" / "bin"
    if not code.exists():
        repo = Path(__file__).resolve().parents[2]
        shutil.copytree(repo / ".agent-bridge/bin", code)
        configs = code.parent.parent / "configs"
        configs.mkdir()
        shutil.copy2(repo / "configs/bridge_identity_registry.json", configs)
        prefix = "Local\\WdPyAsciiParity-" + uuid.uuid4().hex + "-"
        for script in code.glob("*.ps1"):
            source = script.read_text(encoding="utf-8-sig")
            if "Global\\WaggleDanceBridge" in source:
                script.write_text(source.replace("Global\\WaggleDanceBridge", prefix), encoding="utf-8-sig")
    return code


def _run_engine(engine: str, path: str, tmp_path: Path, name: str, script: str, runtime: Path):
    # Per-engine invocation log: exact engine path, argv, native exit, stdout, stderr.
    script_path = tmp_path / f"{name}.ps1"
    script_path.write_text(script, encoding="utf-8-sig")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_BRIDGE_", "WD_BRIDGE_"))}
    env["AGENT_BRIDGE_RUNTIME_ROOT"] = str(runtime)
    argv = [path, "-NoProfile", "-NonInteractive", "-File", str(script_path)]
    completed = subprocess.run(argv, env=env, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=60, check=False)
    (tmp_path / f"{name}.engine-log.json").write_text(json.dumps({
        "engine": engine, "engine_path": path, "argv": argv, "native_exit": completed.returncode,
        "stdout": completed.stdout, "stderr": completed.stderr,
    }, indent=1), encoding="utf-8")
    return completed


@pytest.mark.skipif(os.name != "nt", reason="PowerShell writer/reader parity is Windows-only")
@pytest.mark.parametrize("engine,engine_path", _pinned_engines() or [pytest.param("none", "", marks=pytest.mark.skip(reason="no PowerShell engine"))])
def test_python_and_powershell_writers_agree_on_ascii_keys(
    tmp_path: Path, engine: str, engine_path: str
) -> None:
    code = _fixture_powershell_bin(tmp_path)
    for label, payload in (("poison", _NON_ASCII_KEY_PAYLOADS["payload_raw"]), ("control", _FINNISH_VALUES_PAYLOAD)):
        payload_file = tmp_path / f"{label}.json"
        payload_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        ps_runtime = tmp_path / f"ps-{label}"
        ps = _run_engine(engine, engine_path, tmp_path, f"{engine}-{label}-write", (
            f"& '{code / 'Write-AgentEvent.ps1'}' -Agent operator -Type status -Status evidence "
            "-TaskId fixture/py-ascii-parity -SessionId s -RunId r "
            f"-PayloadJson (Get-Content -Raw -Encoding UTF8 '{payload_file}')\n"), ps_runtime)
        py_root = tmp_path / f"py-{label}"
        event = _event()
        event["payload"] = payload
        try:
            write_bridge_event(bridge_root=py_root, event=event, backend=_PortableTestBackend())
            py_error = None
        except BridgeEventWriteError as exc:
            py_error = str(exc)
        if label == "poison":
            assert ps.returncode != 0 and _ASCII_KEY_REFUSAL in ps.stderr, ps.stderr
            assert py_error is not None and _ASCII_KEY_REFUSAL in py_error
            assert not (ps_runtime / "shared/events.jsonl").exists() and not py_root.exists()
        else:
            assert ps.returncode == 0, ps.stderr
            assert py_error is None
            ps_row = _rows(ps_runtime / "shared/events.jsonl")[-1]
            assert ps_row["payload"] == _rows(_canonical(py_root))[-1]["payload"] == payload


@pytest.mark.skipif(os.name != "nt", reason="PowerShell reader is Windows-only")
@pytest.mark.parametrize("engine,engine_path", _pinned_engines() or [pytest.param("none", "", marks=pytest.mark.skip(reason="no PowerShell engine"))])
@pytest.mark.parametrize("mutant", [False, True])
def test_regression_twin_python_row_and_real_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, engine_path: str, mutant: bool
) -> None:
    # With the guard the real reader still reads the Python-written tail; on
    # MUT_PY_ASCII_KEY_GUARD_DROPPED the poison row lands and the reader refuses it.
    if mutant:
        _drop_reader_row_guard(monkeypatch)
    code = _fixture_powershell_bin(tmp_path)
    root = tmp_path / "bridge"
    write_bridge_event(bridge_root=root, event=_event(1), backend=_PortableTestBackend())
    poison = _event(2)
    poison["payload"] = _NON_ASCII_KEY_PAYLOADS["payload_raw"]
    try:
        write_bridge_event(bridge_root=root, event=poison, backend=_PortableTestBackend())
        landed = True
    except BridgeEventWriteError:
        landed = False
    assert landed is mutant
    tail = _run_engine(engine, engine_path, tmp_path, f"{engine}-reader-{mutant}", (
        f"& '{code / 'Read-AgentBridge.ps1'}' -Raw -NoAckReceived -NoContinuity -Tail 5\n"), root)
    if mutant:
        assert tail.returncode != 0, tail.stdout
        assert "invalid_json" in tail.stderr + tail.stdout
    else:
        assert tail.returncode == 0, tail.stderr


# --- Final-row reader contract (operator WAL item 3, #1833 follow-up) ---------
# Every writer check reads the decoded final row, not the caller's object, and
# that row must pass the whole reader contract: BridgeLogReader.ps1
# JsonContractValidator plus ConvertFrom-Json, measured on PS5 and PS7
# 2026-10-11 (each poison below landed before this change and the real reader
# refused it). Named mutant: MUT_PY_READER_ROW_GUARD_DROPPED.


class _LyingAsciiKey(str):
    def isascii(self) -> bool:  # json.dumps still writes the real code points
        return True


class _LyingStatusType(str):
    def __eq__(self, other: object) -> bool:
        return other == "status" or str.__eq__(self, other)

    def __hash__(self) -> int:
        return hash("status")


def _nest(depth: int, *, container: str = "object") -> object:
    value: object = 1
    for _ in range(depth):
        value = {"d": value} if container == "object" else [value]
    return value


_SAFE = bridge_writer.READER_MAX_SAFE_INTEGER
# The event row object is depth 1, so a payload nested N deep totals N + 1.
_READER_POISON_PAYLOADS = {
    "empty_key": ({"": 1}, "key is empty"),
    "nested_folded_duplicate": ({"x": {"a": 1, "A": 2}}, "repeats after ASCII case folding"),
    "folded_duplicate_in_array": ({"x": [{"Id": 1, "iD": 2}]}, "repeats after ASCII case folding"),
    "integer_over_safe": ({"n": _SAFE + 1}, "integer is outside"),
    "integer_under_safe": ({"n": -_SAFE - 1}, "integer is outside"),
    "object_depth_33": (_nest(32), "nests deeper than 32"),
    "array_depth_33": ({"a": _nest(31, container="array")}, "nests deeper than 32"),
    "lying_isascii_key": ({_LyingAsciiKey("pitk\u00e4"): 1}, _ASCII_KEY_REFUSAL),
}
_READER_BOUNDARY_PAYLOADS = {
    "integer_max_safe": {"n": _SAFE, "m": -_SAFE},
    "object_depth_32": _nest(31),
    "array_depth_32": {"a": _nest(30, container="array")},
    "space_and_dollar_keys": {" ": 1, "$type": "x", "$id": "1", "$ref": "1", "$values": [1]},
    "case_distinct_across_objects": {"a": {"x": 1}, "b": {"X": 2}},
    "numbers": {"big": 1e308, "negative_zero": -0.0, "tiny": 5e-324, "fraction": 0.1},
    "escaped_control_characters": {"a\u0001": "a\u0001\u001f", "line": "\u2028\u2029"},
}


@pytest.mark.parametrize("case", sorted(_READER_POISON_PAYLOADS))
def test_python_writer_refuses_rows_the_reader_refuses(tmp_path: Path, case: str) -> None:
    root = tmp_path / "bridge-never-created"
    payload, refusal = _READER_POISON_PAYLOADS[case]
    event = _event()
    event["payload"] = payload

    with pytest.raises(BridgeEventWriteError, match=re.escape(refusal)):
        write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    assert not root.exists()


@pytest.mark.parametrize("case", sorted(_READER_BOUNDARY_PAYLOADS))
def test_python_writer_keeps_reader_boundary_rows(tmp_path: Path, case: str) -> None:
    root = tmp_path / "bridge"
    event = _event()
    event["payload"] = _READER_BOUNDARY_PAYLOADS[case]

    write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    # Split on LF bytes only: str.splitlines() also splits at U+2028/U+2029.
    last = _canonical(root).read_bytes().split(b"\n")[-2]
    assert json.loads(last)["payload"] == _READER_BOUNDARY_PAYLOADS[case]


def test_python_writer_type_check_reads_the_written_row_not_the_caller_object(tmp_path: Path) -> None:
    # The replayer refuses this type; a caller object that claims "status" must
    # not decide what is written (2026-10-11 retained WAL 88DFBB16 class).
    root = tmp_path / "bridge-never-created"
    event = _event()
    event["type"] = _LyingStatusType("not_a_writer_type")
    assert event["type"] in V1_EVENT_TYPES

    with pytest.raises(BridgeEventWriteError, match="unknown event type: not_a_writer_type"):
        write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    assert not root.exists()


def test_python_writer_deep_recursion_is_a_typed_refusal(tmp_path: Path) -> None:
    # Which guard fires first depends on the platform's C recursion limit: on
    # Windows CPython json.dumps raises RecursionError at this depth, while
    # Linux CPython 3.12+ serializes it and the reader depth guard refuses.
    # Either way it is a typed refusal before anything is created.
    root = tmp_path / "bridge-never-created"
    event = _event()
    event["payload"] = _nest(5000)

    with pytest.raises(BridgeEventWriteError, match="not strict JSON|nests deeper than 32"):
        write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    assert not root.exists()


@pytest.mark.parametrize(
    ("stage", "message"),
    [
        ("dumps", "bridge event is not strict JSON/UTF-8"),
        ("loads", "WAL row does not decode as strict JSON"),
    ],
)
def test_python_writer_recursion_error_is_a_typed_refusal_on_every_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, message: str,
) -> None:
    # Platform-independent twin: force the RecursionError the serializer or
    # the decoder can raise, on the writer's own json reference only.
    def recursion(*args: object, **kwargs: object) -> object:
        raise RecursionError("maximum recursion depth exceeded")

    proxy = type("JsonProxy", (), {})()
    for name in ("dumps", "loads", "JSONDecodeError"):
        setattr(proxy, name, getattr(json, name))
    setattr(proxy, stage, recursion)
    monkeypatch.setattr(bridge_writer, "json", proxy)
    root = tmp_path / "bridge-never-created"

    with pytest.raises(BridgeEventWriteError, match=message):
        write_bridge_event(bridge_root=root, event=_event(), backend=_PortableTestBackend())

    assert not root.exists()


class _ShiftingEvent(Mapping):
    """A caller mapping whose payload changes on every materialization."""

    def __init__(self, base: dict[str, object]) -> None:
        self._base = base
        self.reads = 0

    def __iter__(self):
        self.reads += 1
        return iter(self._base)

    def __len__(self) -> int:
        return len(self._base)

    def __getitem__(self, key: str) -> object:
        return {"read": self.reads} if key == "payload" else self._base[key]


def test_python_writer_sidecars_come_from_the_written_row(tmp_path: Path) -> None:
    root = tmp_path / "bridge"
    event = _ShiftingEvent(_event())

    write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    row = _rows(_canonical(root))[-1]
    last = json.loads((root / "shared" / "last_codex.json").read_text(encoding="utf-8"))
    assert event.reads == 1
    assert last == row
    assert row["payload"] == {"read": 1}


@pytest.mark.parametrize("case", sorted(_READER_POISON_PAYLOADS))
def test_mutant_py_reader_row_guard_dropped_lands_each_reader_poison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _drop_reader_row_guard(monkeypatch)
    root = tmp_path / "bridge"
    event = _event()
    event["payload"] = _READER_POISON_PAYLOADS[case][0]

    write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    assert _canonical(root).exists()


@pytest.mark.skipif(os.name != "nt", reason="PowerShell reader is Windows-only")
@pytest.mark.parametrize("engine,engine_path", _pinned_engines() or [pytest.param("none", "", marks=pytest.mark.skip(reason="no PowerShell engine"))])
def test_real_reader_agrees_with_the_python_row_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, engine_path: str
) -> None:
    # Parity, both ways: every boundary row the guard keeps is read by the real
    # reader, and every row it refuses (written here through the mutant) is
    # refused by the real reader.
    code = _fixture_powershell_bin(tmp_path)

    def read(root: Path, name: str) -> subprocess.CompletedProcess[str]:
        return _run_engine(engine, engine_path, tmp_path, f"{engine}-{name}", (
            f"& '{code / 'Read-AgentBridge.ps1'}' -Raw -NoAckReceived -NoContinuity -Tail 50\n"), root)

    kept = tmp_path / "kept"
    for index, case in enumerate(sorted(_READER_BOUNDARY_PAYLOADS), start=1):
        event = _event(index)
        event["payload"] = _READER_BOUNDARY_PAYLOADS[case]
        write_bridge_event(bridge_root=kept, event=event, backend=_PortableTestBackend())
    tail = read(kept, "kept")
    assert tail.returncode == 0, tail.stderr

    _drop_reader_row_guard(monkeypatch)
    for case in sorted(_READER_POISON_PAYLOADS):
        root = tmp_path / f"poison-{case}"
        write_bridge_event(bridge_root=root, event=_event(1), backend=_PortableTestBackend())
        event = _event(2)
        event["payload"] = _READER_POISON_PAYLOADS[case][0]
        write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())
        tail = read(root, f"poison-{case}")
        assert tail.returncode != 0, (case, tail.stdout)
        assert "invalid_json" in tail.stderr + tail.stdout, (case, tail.stderr)


# --- Writers escape Unicode separators for readers using str.splitlines. ---
# Named mutant: MUT_PY_LINE_SEPARATOR_ESCAPE_DROPPED (raw U+0085/U+2028/U+2029).
_LINE_SEPARATOR_MESSAGE = "a\u0085b\u2028c\u2029d"


def test_python_writer_escapes_line_separators_for_line_split_readers(tmp_path: Path) -> None:
    from tools.check_bridge_changes_requested import _read_events

    root = tmp_path / "bridge"
    event = _event()
    event["message"] = _LINE_SEPARATOR_MESSAGE
    event["payload"] = {"note": _LINE_SEPARATOR_MESSAGE}

    write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    data = _canonical(root).read_bytes()
    for raw in ("\u0085", "\u2028", "\u2029"):
        assert raw.encode("utf-8") not in data
    assert len(data.decode("utf-8").splitlines()) == data.count(b"\n") == 1
    row = _read_events(_canonical(root))[-1]
    assert row["message"] == row["payload"]["note"] == _LINE_SEPARATOR_MESSAGE


def test_mutant_py_line_separator_escape_dropped_breaks_splitlines_but_not_veto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools.check_bridge_changes_requested import _read_events

    monkeypatch.setattr(bridge_writer, "_LINE_SEPARATOR_ESCAPES", {})
    root = tmp_path / "bridge"
    event = _event()
    event["message"] = _LINE_SEPARATOR_MESSAGE

    write_bridge_event(bridge_root=root, event=event, backend=_PortableTestBackend())

    path = _canonical(root)
    data = path.read_bytes()
    for separator in ("\u0085", "\u2028", "\u2029"):
        assert separator.encode("utf-8") in data
    # The mutant breaks consumers that split on Unicode line boundaries.
    fragments = data.decode("utf-8").splitlines()
    assert len(fragments) == 4
    with pytest.raises(json.JSONDecodeError):
        json.loads(fragments[0])

    # The veto reader uses LF framing and must keep the original message.
    assert data.count(b"\n") == 1
    assert [row["message"] for row in _read_events(path)] == [_LINE_SEPARATOR_MESSAGE]
