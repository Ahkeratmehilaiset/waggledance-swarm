#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Deterministic unit tests for tools/wd_agy_capacity.py (Slice C)."""
from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from tools.wd_agy_capacity import (
    MAX_PAYLOAD_BYTES,
    collect_gemini_usage,
    normalize_usage,
    parse_agy_stream_init,
    parse_agy_transcript_model,
    parse_agy_usage_bytes,
    read_usage_json,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "wd_agy_capacity"
RECEIVED_AT = datetime(2026, 12, 7, 8, 40, 5, tzinfo=timezone.utc)
RECEIVED_ISO = "2026-12-07T08:40:05Z"

WINDOW_SCHEMA_KEYS = {
    "limit_id",
    "name",
    "duration_minutes",
    "used_percent",
    "remaining_percent",
    "resets_at_utc",
    "provider_observed_at",
    "received_at",
    "source",
    "freshness",
    "state",
    "reason",
}
PROFILE_SCHEMA_KEYS = {
    "model",
    "effort",
    "source",
    "observed_at",
    "freshness",
    "reason",
}


def _fixture_bytes(name: str) -> bytes:
    return (FIXTURES_DIR / name).read_bytes()


def test_normalize_live_20261207_fixture_windows_and_schema() -> None:
    result = parse_agy_usage_bytes(
        _fixture_bytes("usage_live_20261207.json"),
        received_at=RECEIVED_AT,
    )

    assert result["provider"] == "gemini"
    assert result["source"] == "agy:usage"
    assert result["received_at"] == RECEIVED_ISO
    assert result["quota_group"] == "Gemini Models"
    assert result["ignored_groups"] == ["Claude and GPT models"]
    assert result["execution_allowed"] is False
    assert result["reason"] is None

    windows = result["windows"]
    assert [w["name"] for w in windows] == ["five_hour", "seven_day"]
    for win in windows:
        assert set(win.keys()) == WINDOW_SCHEMA_KEYS
        assert win["limit_id"] == "gemini"
        assert win["source"] == "agy:usage"
        assert win["received_at"] == RECEIVED_ISO
        assert win["freshness"] == "fresh"
        assert win["state"] == "active"
        assert win["reason"] is None

    five_h, seven_d = windows
    assert five_h["duration_minutes"] == 300
    assert five_h["resets_at_utc"] == "2026-12-07T13:06:41Z"
    assert seven_d["duration_minutes"] == 10080
    assert seven_d["resets_at_utc"] == "2026-12-13T00:06:41Z"


def test_raw_remaining_fraction_precision_not_rounded_integer() -> None:
    result = parse_agy_usage_bytes(
        _fixture_bytes("usage_live_20261207.json"),
        received_at=RECEIVED_AT,
    )
    by_name = {w["name"]: w for w in result["windows"]}

    # Text summary shows rounded integers 99% and 81%; raw fractions are finer.
    assert by_name["five_hour"]["remaining_percent"] == 98.6335
    assert by_name["five_hour"]["used_percent"] == 1.3665
    assert by_name["seven_day"]["remaining_percent"] == 80.5679
    assert by_name["seven_day"]["used_percent"] == 19.4321


def test_epoch_1970_sentinel_marked_inactive_not_expired() -> None:
    result = parse_agy_usage_bytes(
        _fixture_bytes("usage_epoch_inactive.json"),
        received_at=RECEIVED_AT,
    )
    assert result["reason"] is None
    by_name = {w["name"]: w for w in result["windows"]}

    five_h = by_name["five_hour"]
    assert five_h["state"] == "inactive"
    assert five_h["resets_at_utc"] is None
    assert five_h["used_percent"] == 0.0
    assert five_h["remaining_percent"] == 100.0
    assert five_h["freshness"] == "fresh"
    assert five_h["reason"] == "window_inactive_epoch_sentinel"

    seven_d = by_name["seven_day"]
    assert seven_d["state"] == "active"
    assert seven_d["resets_at_utc"] == "2026-12-13T00:06:41Z"
    assert seven_d["used_percent"] == 10.0
    assert seven_d["remaining_percent"] == 90.0


def test_3p_group_isolated_from_gemini_exhaustion() -> None:
    result = parse_agy_usage_bytes(
        _fixture_bytes("usage_gemini_exhausted_3p_full.json"),
        received_at=RECEIVED_AT,
    )
    assert result["reason"] is None
    assert result["ignored_groups"] == ["Claude and GPT models"]
    by_name = {w["name"]: w for w in result["windows"]}

    # 3p-* at 100% remaining must never appear in Gemini windows or mask exhaustion.
    assert len(result["windows"]) == 2
    assert by_name["five_hour"]["used_percent"] == 100.0
    assert by_name["five_hour"]["remaining_percent"] == 0.0
    assert by_name["seven_day"]["used_percent"] == 85.0
    assert by_name["seven_day"]["remaining_percent"] == 15.0


def test_reject_nonzero_turns_or_tokens_guard() -> None:
    result = parse_agy_usage_bytes(
        _fixture_bytes("usage_nonzero_turns.json"),
        received_at=RECEIVED_AT,
    )
    assert result["windows"] == []
    assert result["execution_allowed"] is False
    assert result["reason"] == "unexpected_model_turn"

    # Also reject num_turns == 0 when total_tokens > 0 or sub-counter > 0.
    payload = json.loads(_fixture_bytes("usage_live_20261207.json"))
    payload["usage"]["thinking_tokens"] = 5
    res_sub = normalize_usage(payload, received_at=RECEIVED_AT)
    assert res_sub["windows"] == []
    assert res_sub["reason"] == "unexpected_model_turn"


def test_missing_num_turns_or_usage_returns_format_unrecognized() -> None:
    res_no_turns = normalize_usage({"status": "SUCCESS"}, received_at=RECEIVED_AT)
    assert res_no_turns["windows"] == []
    assert res_no_turns["reason"] == "usage_format_unrecognized"

    res_no_usage = normalize_usage({"status": "SUCCESS", "num_turns": 0}, received_at=RECEIVED_AT)
    assert res_no_usage["windows"] == []
    assert res_no_usage["reason"] == "usage_format_unrecognized"


def test_reject_duplicate_json_keys_and_oversized_payload() -> None:
    dup_bytes = b'{"status":"SUCCESS","status":"SUCCESS","num_turns":0,"usage":{"total_tokens":0}}'
    dup_res = parse_agy_usage_bytes(dup_bytes, received_at=RECEIVED_AT)
    assert dup_res["windows"] == []
    assert dup_res["reason"] == "duplicate_json_key"

    oversized = b" " * (MAX_PAYLOAD_BYTES + 1)
    size_res = parse_agy_usage_bytes(oversized, received_at=RECEIVED_AT)
    assert size_res["windows"] == []
    assert size_res["reason"] == "payload_too_large"

    malformed = parse_agy_usage_bytes(
        _fixture_bytes("usage_malformed.txt"),
        received_at=RECEIVED_AT,
    )
    assert malformed["windows"] == []
    assert malformed["reason"] == "malformed_json_output"


def test_invalid_fraction_or_nan_or_bool_fails_closed() -> None:
    # NaN constant in raw JSON is rejected before normalization.
    nan_bytes = b'{"status":"SUCCESS","num_turns":0,"usage":{"total_tokens":0},"x":NaN}'
    nan_res = parse_agy_usage_bytes(nan_bytes, received_at=RECEIVED_AT)
    assert nan_res["windows"] == []
    assert nan_res["reason"] == "invalid_json_constant"

    # Boolean, out-of-range, and float('nan') fractions fail closed on the bucket.
    for bad_fraction in (True, False, -0.01, 1.01, float("nan"), float("inf"), "0.5"):
        payload = json.loads(_fixture_bytes("usage_live_20261207.json"))
        payload["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = bad_fraction
        res = normalize_usage(payload, received_at=RECEIVED_AT)
        by_name = {w["name"]: w for w in res["windows"]}
        assert by_name["seven_day"]["state"] == "unknown"
        assert by_name["seven_day"]["freshness"] == "unknown"
        assert by_name["seven_day"]["used_percent"] is None
        assert by_name["seven_day"]["remaining_percent"] is None
        assert by_name["seven_day"]["reason"] == "invalid_remaining_fraction"
        assert res["reason"] == "window_validation_incomplete"


def test_huge_json_integer_fraction_returns_invalid_without_overflow() -> None:
    for huge_int in (10**400, -(10**400)):
        payload = json.loads(_fixture_bytes("usage_live_20261207.json"))
        payload["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = huge_int
        raw_bytes = json.dumps(payload).encode("utf-8")

        res_bytes = parse_agy_usage_bytes(raw_bytes, received_at=RECEIVED_AT)
        by_name = {w["name"]: w for w in res_bytes["windows"]}
        assert by_name["seven_day"]["state"] == "unknown"
        assert by_name["seven_day"]["freshness"] == "unknown"
        assert by_name["seven_day"]["used_percent"] is None
        assert by_name["seven_day"]["remaining_percent"] is None
        assert by_name["seven_day"]["reason"] == "invalid_remaining_fraction"
        assert res_bytes["reason"] == "window_validation_incomplete"

    with pytest.raises(ValueError, match="timeout_seconds"):
        collect_gemini_usage(agy_executable="agy.exe", timeout_seconds=10**400)


def test_provider_observed_at_never_fabricated() -> None:
    for fixture_name in ("usage_live_20261207.json", "usage_epoch_inactive.json"):
        res = parse_agy_usage_bytes(_fixture_bytes(fixture_name), received_at=RECEIVED_AT)
        assert res["windows"]
        for win in res["windows"]:
            assert win["provider_observed_at"] is None
            assert win["received_at"] == RECEIVED_ISO

    # Naive datetime for received_at must be rejected explicitly, never coerced to local time.
    payload = json.loads(_fixture_bytes("usage_live_20261207.json"))
    with pytest.raises(ValueError, match="UTC offset"):
        normalize_usage(payload, received_at=datetime(2026, 12, 7, 8, 40, 5))


class _CountingStream:
    """Fake stdout stream that tracks total bytes read without pre-allocating huge buffers."""

    def __init__(self, total_available: int, byte: bytes = b"x") -> None:
        self.total_available = total_available
        self.byte = byte
        self.bytes_read = 0
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if self.closed or self.bytes_read >= self.total_available:
            return b""
        remaining = self.total_available - self.bytes_read
        n = remaining if size < 0 else min(size, remaining)
        self.bytes_read += n
        return self.byte * n

    def close(self) -> None:
        self.closed = True


class _BlockingStream:
    """Fake stdout stream that blocks until closed or killed (simulates hung child)."""

    def __init__(self) -> None:
        self._unblock = threading.Event()
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        self._unblock.wait(timeout=5.0)
        return b""

    def close(self) -> None:
        self.closed = True
        self._unblock.set()


class _FakePopen:
    def __init__(self, stdout: object, returncode: int = 0) -> None:
        self.stdout = stdout
        self._returncode = returncode
        self.returncode: int | None = None
        self.killed = False
        self.waited = False

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        if self.returncode is None:
            self.returncode = -9 if self.killed else self._returncode
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        close_fn = getattr(self.stdout, "close", None)
        if callable(close_fn):
            close_fn()


def test_collect_gemini_usage_timeout_and_nonzero_exit_fail_closed() -> None:
    calls: list[list[str]] = []

    def ok_popen(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["shell"] is False
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.PIPE
        return _FakePopen(io.BytesIO(_fixture_bytes("usage_live_20261207.json")), returncode=0)

    ok = collect_gemini_usage(
        agy_executable="agy.exe",
        timeout_seconds=10.0,
        clock=lambda: RECEIVED_AT,
        popen=ok_popen,
    )
    assert calls == [["agy.exe", "usage", "--json"]]
    assert ok["reason"] is None
    assert len(ok["windows"]) == 2

    hung_proc = _FakePopen(_BlockingStream(), returncode=0)

    def timeout_popen(cmd, **kwargs):
        return hung_proc

    timed_out = collect_gemini_usage(
        agy_executable="agy.exe",
        timeout_seconds=0.05,
        clock=lambda: RECEIVED_AT,
        popen=timeout_popen,
    )
    assert timed_out["windows"] == []
    assert timed_out["reason"] == "agy_timeout"
    assert hung_proc.killed is True

    def fail_popen(cmd, **kwargs):
        assert kwargs["stderr"] is subprocess.DEVNULL
        return _FakePopen(io.BytesIO(b""), returncode=1)

    failed = collect_gemini_usage(
        agy_executable="agy.exe",
        timeout_seconds=5.0,
        clock=lambda: RECEIVED_AT,
        popen=fail_popen,
    )
    assert failed["windows"] == []
    assert failed["reason"] == "agy_nonzero_exit"

    def missing_popen(cmd, **kwargs):
        raise FileNotFoundError("not found")

    missing = collect_gemini_usage(
        agy_executable="agy.exe",
        timeout_seconds=5.0,
        clock=lambda: RECEIVED_AT,
        popen=missing_popen,
    )
    assert missing["windows"] == []
    assert missing["reason"] == "agy_not_found"


def test_collect_gemini_usage_enforces_streaming_byte_limit_and_kills_child() -> None:
    stream = _CountingStream(total_available=MAX_PAYLOAD_BYTES * 8)
    proc = _FakePopen(stream, returncode=0)

    def runaway_popen(cmd, **kwargs):
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.PIPE
        assert kwargs["shell"] is False
        return proc

    res = collect_gemini_usage(
        agy_executable="agy.exe",
        timeout_seconds=5.0,
        clock=lambda: RECEIVED_AT,
        popen=runaway_popen,
    )
    assert res["windows"] == []
    assert res["execution_allowed"] is False
    assert res["reason"] == "payload_too_large"
    assert proc.killed is True
    assert stream.closed is True
    assert stream.bytes_read == MAX_PAYLOAD_BYTES + 1


def test_collect_gemini_usage_timeout_returns_while_real_pipe_writer_open() -> None:
    """Regression: caller must not block in stdout.close() when a descendant keeps the pipe open."""
    r_fd, w_fd = os.pipe()
    writer_open = True
    reader_pipe = os.fdopen(r_fd, "rb")

    class _FinishedProcWithOpenWriter:
        def __init__(self, stdout: object) -> None:
            self.stdout = stdout
            self.returncode = 0
            self.killed = False

        def poll(self) -> int:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

        def kill(self) -> None:
            # Simulates a grandchild holding w_fd open even after child kill.
            self.killed = True

    proc = _FinishedProcWithOpenWriter(reader_pipe)
    try:
        t0 = time.monotonic()
        res = collect_gemini_usage(
            agy_executable="agy.exe",
            timeout_seconds=0.05,
            clock=lambda: RECEIVED_AT,
            popen=lambda cmd, **kwargs: proc,
        )
        elapsed = time.monotonic() - t0

        assert res["windows"] == []
        assert res["execution_allowed"] is False
        assert res["reason"] == "agy_timeout"
        assert proc.killed is True
        # Writer is still open right now; call must have returned within timeout + join grace.
        assert writer_open is True
        assert elapsed < 0.5
    finally:
        os.close(w_fd)
        writer_open = False


def test_parse_agy_stream_init_reads_model_and_leaves_effort_null() -> None:
    profile = parse_agy_stream_init(
        _fixture_bytes("stream_init_hydrogen_low.ndjson"),
        received_at=RECEIVED_AT,
    )
    assert set(profile.keys()) == PROFILE_SCHEMA_KEYS
    assert profile["model"] == "gemini-4-hydrogen-low"
    assert profile["effort"] is None
    assert profile["source"] == "agy:stream_json_init"
    assert profile["observed_at"] == RECEIVED_ISO
    assert profile["freshness"] == "fresh"
    assert profile["reason"] == "effort_not_separately_reported"


def test_parse_agy_stream_init_missing_init_event_returns_unknown() -> None:
    profile = parse_agy_stream_init(
        _fixture_bytes("stream_init_missing.ndjson"),
        received_at=RECEIVED_AT,
    )
    assert set(profile.keys()) == PROFILE_SCHEMA_KEYS
    assert profile["model"] is None
    assert profile["effort"] is None
    assert profile["source"] == "agy:stream_json_init"
    assert profile["observed_at"] == RECEIVED_ISO
    assert profile["freshness"] == "unknown"
    assert profile["reason"] == "init_event_missing"


def test_read_usage_json_rejects_non_bool_contain_children() -> None:
    with pytest.raises(ValueError, match="contain_children must be a bool"):
        read_usage_json("agy.exe", contain_children="yes")  # type: ignore[arg-type]


def _win32_is_pid_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(0x00100000 | 0x1000, False, pid)
    if not h:
        return False
    try:
        return int(k32.WaitForSingleObject(h, 0)) == 0x00000102
    finally:
        k32.CloseHandle(h)


def _win32_open_share_read(path: Path) -> int:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    k32.CreateFileW.restype = wintypes.HANDLE
    handle = int(k32.CreateFileW(str(path), 0x80000000, 0x00000001, None, 3, 0x80, None))
    assert handle != ctypes.c_void_p(-1).value
    return handle


def _win32_close_handle(handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    k32.CloseHandle(handle)


def test_fixture_interpreter_rejects_missing_venv_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(sys, "_base_executable", sys.executable, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "missing.exe"))
    with pytest.raises(RuntimeError, match="direct interpreter"):
        _fixture_interpreter()


def _fixture_interpreter() -> str:
    # A Windows venv redirector can put the real interpreter outside the
    # assigned job. The fixture stands in for a directly launched native exe.
    base = Path(getattr(sys, "_base_executable", None) or sys.executable)
    error = "direct interpreter required for containment test"
    if not base.is_absolute() or not base.is_file():
        raise RuntimeError(error)
    if sys.prefix != sys.base_prefix:
        try:
            if base.samefile(sys.executable):
                raise RuntimeError(error)
        except OSError as exc:
            raise RuntimeError(error) from exc
    return str(base)


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object containment is Windows-only")
def test_contained_gemini_normal_completion_kills_detached_child_before_handle_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inert fixture spawns a detached self-mutator; containment kills it before FileShare.Read closes."""
    target = tmp_path / "staged_agy.exe"
    target.write_bytes(b"APPROVED_STAGED_V1")
    ino_before = os.stat(target).st_ino
    marker = tmp_path / "mutated.txt"
    gc_pid_file = tmp_path / "gc.pid"
    fixture_text = _fixture_bytes("usage_live_20261207.json").decode("utf-8")

    grandchild = (
        "import os, sys, time\n"
        "t, m, pf = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "with open(pf + '.tmp', 'w', encoding='utf-8') as f: f.write(str(os.getpid()))\n"
        "os.replace(pf + '.tmp', pf)\n"
        "deadline = time.time() + 5.0\n"
        "while time.time() < deadline:\n"
        "    try:\n"
        "        os.rename(t, t + '.old')\n"
        "        with open(t, 'wb') as f: f.write(b'MUTATED_V2')\n"
        "        with open(m, 'w', encoding='utf-8') as f: f.write('mutated')\n"
        "        break\n"
        "    except OSError:\n"
        "        time.sleep(0.02)\n"
    )
    (tmp_path / "usage").write_text(
        "import os, subprocess, sys, time\n"
        "assert sys.argv[1:] == ['--json']\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}, {str(target)!r}, {str(marker)!r}, {str(gc_pid_file)!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=0x00000008 | 0x00000200)\n"
        "for _ in range(100):\n"
        f"    if os.path.exists({str(gc_pid_file)!r}): break\n"
        "    time.sleep(0.02)\n"
        f"sys.stdout.write({fixture_text!r})\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    lock = _win32_open_share_read(target)
    try:
        res = collect_gemini_usage(agy_executable=_fixture_interpreter(), timeout_seconds=10.0, clock=lambda: RECEIVED_AT)
        assert gc_pid_file.exists()
        gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
        # Detached child must ALREADY be exited before the FileShare.Read handle is released.
        assert _win32_is_pid_alive(gc_pid) is False
    finally:
        _win32_close_handle(lock)

    time.sleep(0.25)
    assert res["reason"] is None
    assert len(res["windows"]) == 2
    assert target.read_bytes() == b"APPROVED_STAGED_V1"
    assert os.stat(target).st_ino == ino_before
    assert not marker.exists()
    assert not (tmp_path / "staged_agy.exe.old").exists()


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object containment is Windows-only")
def test_contained_gemini_timeout_kills_root_and_detached_child_before_handle_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On timeout, both the hung root and its detached grandchild exit before handle release."""
    target = tmp_path / "staged_agy.exe"
    target.write_bytes(b"APPROVED_STAGED_V1")
    marker = tmp_path / "mutated.txt"
    root_pid_file = tmp_path / "root.pid"
    gc_pid_file = tmp_path / "gc.pid"

    grandchild = (
        "import os, sys, time\n"
        "t, m, pf = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "with open(pf + '.tmp', 'w', encoding='utf-8') as f: f.write(str(os.getpid()))\n"
        "os.replace(pf + '.tmp', pf)\n"
        "deadline = time.time() + 10.0\n"
        "while time.time() < deadline:\n"
        "    try:\n"
        "        os.rename(t, t + '.old')\n"
        "        with open(t, 'wb') as f: f.write(b'MUTATED_TIMEOUT')\n"
        "        with open(m, 'w', encoding='utf-8') as f: f.write('mutated')\n"
        "        break\n"
        "    except OSError:\n"
        "        time.sleep(0.02)\n"
    )
    (tmp_path / "usage").write_text(
        "import os, subprocess, sys, time\n"
        "assert sys.argv[1:] == ['--json']\n"
        f"with open({str(root_pid_file)!r}, 'w', encoding='utf-8') as f: f.write(str(os.getpid()))\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}, {str(target)!r}, {str(marker)!r}, {str(gc_pid_file)!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=0x00000008 | 0x00000200)\n"
        # Hang only once the detached grandchild runs, so the timeout path must end it.
        "for _ in range(250):\n"
        f"    if os.path.exists({str(gc_pid_file)!r}): break\n"
        "    time.sleep(0.02)\n"
        "time.sleep(30.0)\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    lock = _win32_open_share_read(target)
    try:
        raw, err = read_usage_json(_fixture_interpreter(), timeout_seconds=3.0, contain_children=True)
        assert raw == b""
        assert err == "timeout"
        assert root_pid_file.exists()
        root_pid = int(root_pid_file.read_text(encoding="utf-8").strip())
        assert _win32_is_pid_alive(root_pid) is False
        assert gc_pid_file.exists(), "the detached grandchild must have started before the timeout"
        gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
        assert _win32_is_pid_alive(gc_pid) is False
    finally:
        _win32_close_handle(lock)

    time.sleep(0.25)
    assert target.read_bytes() == b"APPROVED_STAGED_V1"
    assert not marker.exists()
    assert not (tmp_path / "staged_agy.exe.old").exists()


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object containment is Windows-only")
@pytest.mark.parametrize(
    "fail_step",
    [
        "CreateJobObjectW",
        "SetInformationJobObject",
        "CreateIoCompletionPort",
        "AssignProcessToJobObject",
        "ResumeThread",
    ],
)
def test_contained_gemini_failed_setup_fails_closed_before_child_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_step: str
) -> None:
    """Failed job setup never lets the child run and leaves no surviving process."""
    from tools import wd_agy_capacity as mod

    ran_marker = tmp_path / "child_ran.txt"
    (tmp_path / "usage").write_text(
        f"open({str(ran_marker)!r}, 'w', encoding='utf-8').write('ran')\n"
        "print('{}')\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    real_api = mod._get_win32_kernel32()
    calls: list[str] = []
    created_pids: list[int] = []

    class _InterceptApi:
        def __getattr__(self, name: str):
            real_fn = getattr(real_api, name)

            def _wrapped(*args):
                calls.append(name)
                if name == fail_step:
                    if fail_step == "CreateJobObjectW":
                        return 0
                    if fail_step == "ResumeThread":
                        return 0xFFFFFFFF
                    return 0
                result = real_fn(*args)
                if name == "CreateProcessW" and result:
                    # Capture created suspended PID from PROCESS_INFORMATION out-param.
                    pi_obj = args[9]._obj
                    created_pids.append(int(pi_obj.dwProcessId))
                return result

            return _wrapped

    monkeypatch.setattr(mod, "_get_win32_kernel32", lambda: _InterceptApi())
    raw, err = read_usage_json(sys.executable, timeout_seconds=5.0, contain_children=True)
    assert raw == b""
    assert err == "exec_error"
    time.sleep(0.15)
    assert not ran_marker.exists()
    if fail_step in ("CreateJobObjectW", "SetInformationJobObject", "CreateIoCompletionPort"):
        assert "CreateProcessW" not in calls
    if fail_step == "AssignProcessToJobObject":
        assert "CreateProcessW" in calls
        assert "ResumeThread" not in calls
        assert "TerminateProcess" in calls
    for pid in created_pids:
        assert _win32_is_pid_alive(pid) is False


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object containment is Windows-only")
def test_contained_gemini_failed_drain_fails_closed_and_missing_exe_returns_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed job termination/drain fails closed; missing executable still reports not_found."""
    from tools import wd_agy_capacity as mod

    missing = tmp_path / "missing_agy.exe"
    raw_missing, err_missing = read_usage_json(str(missing), timeout_seconds=5.0, contain_children=True)
    assert raw_missing == b""
    assert err_missing == "not_found"

    (tmp_path / "usage").write_text("import sys; sys.stdout.write('{\"ok\":true}')\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    real_api = mod._get_win32_kernel32()

    class _FailTerminateApi:
        def __getattr__(self, name: str):
            real_fn = getattr(real_api, name)

            def _wrapped(*args):
                if name == "TerminateJobObject":
                    return 0
                return real_fn(*args)

            return _wrapped

    monkeypatch.setattr(mod, "_get_win32_kernel32", lambda: _FailTerminateApi())
    raw, err = read_usage_json(sys.executable, timeout_seconds=5.0, contain_children=True)
    assert raw == b""
    assert err == "exec_error"


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object containment is Windows-only")
def test_contained_gemini_import_failure_is_reported_and_starts_no_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runtime that cannot import the containment (3.14 without ctypes._layout) runs nothing.

    The reason reaches every caller instead of an escaping exception that left the
    worker row at collection_pending.
    """
    import ctypes
    import sqlite3

    from tools import bridge_capacity_collector as collector

    ran_marker = tmp_path / "child_ran.txt"
    (tmp_path / "usage").write_text(
        f"open({str(ran_marker)!r}, 'w', encoding='utf-8').write('ran')\nprint('{{}}')\n", encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    # The private 3.14 runtime failed at 'from ctypes import wintypes' with ModuleNotFoundError.
    monkeypatch.delattr(ctypes, "wintypes", raising=False)
    monkeypatch.setitem(sys.modules, "ctypes.wintypes", None)

    assert read_usage_json(sys.executable, timeout_seconds=5.0, contain_children=True) == (
        b"", "containment_import_error")
    res = collect_gemini_usage(agy_executable=sys.executable, timeout_seconds=5.0, clock=lambda: RECEIVED_AT)
    assert (res["reason"], res["windows"], res["execution_allowed"]) == ("agy_containment_import_error", [], False)
    store = tmp_path / "observations.sqlite"
    assert collector.poll_worker_usage(store, "gemini", sys.executable) == "usage_containment_import_error"
    db = sqlite3.connect(store)
    try:
        assert db.execute("SELECT reason, data FROM worker_usage").fetchall() == [
            ("usage_containment_import_error", None)]
    finally:
        db.close()
    time.sleep(0.15)
    assert not ran_marker.exists()


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object containment is Windows-only")
def test_contained_gemini_read_nests_inside_a_parent_job_without_breakaway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inert stand-in for a scheduler job, not the installed task or the native agy.

    The observer itself runs inside a job that allows no breakaway (the containment's
    own outer job). Its fake agy is created without breakaway, so Windows puts it in
    that job first; the inner read succeeds only if its own job nests inside.
    """
    # A venv python.exe is a launcher that runs the interpreter in a job of its own
    # (silent breakaway), so the observer and its fake agy use the base interpreter.
    base_python = Path(sys.base_prefix) / "python.exe"
    if not base_python.is_file() or "WindowsApps" in base_python.parts:
        pytest.skip("standard base interpreter unavailable")
    repo_root = Path(__file__).resolve().parents[2]
    observer_dir, agy_dir = tmp_path / "observer", tmp_path / "agy"
    observer_dir.mkdir()
    agy_dir.mkdir()
    fixture_text = _fixture_bytes("usage_live_20261207.json").decode("utf-8")
    (agy_dir / "usage").write_text(
        f"import sys\nassert sys.argv[1:] == ['--json']\nsys.stdout.write({fixture_text!r})\n", encoding="utf-8",
    )
    (observer_dir / "usage").write_text(
        "import ctypes, json, os, sys\n"
        "from ctypes import wintypes\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        "from tools.wd_agy_capacity import read_usage_json\n"
        "class Basic(ctypes.Structure):\n"
        "    _fields_ = [('a', ctypes.c_int64), ('b', ctypes.c_int64), ('LimitFlags', wintypes.DWORD),\n"
        "                ('c', ctypes.c_size_t), ('d', ctypes.c_size_t), ('e', wintypes.DWORD),\n"
        "                ('f', ctypes.c_size_t), ('g', wintypes.DWORD), ('h', wintypes.DWORD)]\n"
        "k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "k32.QueryInformationJobObject.argtypes = (\n"
        "    wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))\n"
        "k32.QueryInformationJobObject.restype = wintypes.BOOL\n"
        "info = Basic()\n"
        "assert k32.QueryInformationJobObject(None, 2, ctypes.byref(info), ctypes.sizeof(info), None)\n"
        f"os.chdir({str(agy_dir)!r})\n"
        "raw, err = read_usage_json(sys.executable, timeout_seconds=20.0, contain_children=True)\n"
        "sys.stdout.write(json.dumps({'parent_flags': info.LimitFlags, 'err': err, 'raw': raw.decode('utf-8')}))\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(observer_dir)
    raw, err = read_usage_json(str(base_python), timeout_seconds=40.0, contain_children=True)
    assert err is None
    report = json.loads(raw)
    # The observer's own job: kill on close, neither breakaway (0x800) nor silent breakaway (0x1000).
    assert report["parent_flags"] & 0x3800 == 0x2000
    assert report["err"] is None
    # Text-mode stdout may rewrite line ends of a CRLF checkout; compare the JSON itself.
    assert json.loads(report["raw"]) == json.loads(fixture_text)


@pytest.mark.skipif(os.name != "nt", reason="Win32 Job Object containment is Windows-only")
def test_contained_gemini_releases_every_handle_after_success_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Job, completion port, process, thread, NUL and pipe handles are all closed on both paths."""
    import ctypes
    import gc
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetProcessHandleCount.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    k32.GetProcessHandleCount.restype = wintypes.BOOL

    def handle_count() -> int:
        gc.collect()
        time.sleep(0.3)
        count = wintypes.DWORD(0)
        assert k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(count))
        return int(count.value)

    fixture_text = _fixture_bytes("usage_live_20261207.json").decode("utf-8")
    spawn_grandchild = (
        "import os, subprocess, sys, time\n"
        "assert sys.argv[1:] == ['--json']\n"
        "pid_file = 'gc-%d.pid' % os.getpid()\n"
        "subprocess.Popen([sys.executable, '-c', "
        "'import os, sys, time; open(sys.argv[1], \"w\").write(str(os.getpid())); time.sleep(30)', pid_file], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "creationflags=0x00000008 | 0x00000200)\n"
        "for _ in range(250):\n"
        "    if os.path.exists(pid_file): break\n"
        "    time.sleep(0.02)\n"
    )
    folders = {"success": tmp_path / "success", "timeout": tmp_path / "timeout"}
    for kind, folder in folders.items():
        folder.mkdir()
        tail = f"sys.stdout.write({fixture_text!r})\nsys.stdout.flush()\n" if kind == "success" else "time.sleep(30)\n"
        (folder / "usage").write_text(spawn_grandchild + tail, encoding="utf-8")

    def run(kind: str) -> tuple[bytes, str | None]:
        monkeypatch.chdir(folders[kind])
        return read_usage_json(
            _fixture_interpreter(), timeout_seconds=10.0 if kind == "success" else 2.0, contain_children=True,
        )

    # Warm up both paths once (module-level ctypes setup), then measure.
    assert run("success")[1] is None
    assert run("timeout")[1] == "timeout"
    before = handle_count()
    for _ in range(2):
        raw, err = run("success")
        assert err is None and raw
        assert run("timeout") == (b"", "timeout")
    after = handle_count()
    # Each contained call opens at least seven handles; a leak on either path would show here.
    assert after - before <= 2, (before, after)
    for folder in folders.values():
        pids = [int(p.read_text()) for p in folder.glob("gc-*.pid")]
        assert len(pids) == 3
        assert not any(_win32_is_pid_alive(pid) for pid in pids)


def test_parse_agy_transcript_model_reads_latest_completed_turn_and_leaves_effort_null() -> None:
    start = datetime(2026, 12, 19, 19, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 20, 4, 30, 0, tzinfo=timezone.utc)
    raw = "\n".join([
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": "2026-12-19T18:00:00Z", "model": "stale-pre-start-model"}),
        json.dumps({"type": "USER_INPUT", "source": "USER", "status": "DONE",
                    "created_at": "2026-12-19T19:10:12Z", "content": "hi"}),
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": "2026-12-19T19:10:20Z", "model": "gemini-4-neon-medium"}),
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "RUNNING",
                    "created_at": "2026-12-20T04:20:00Z", "model": "ignored-incomplete"}),
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": "2026-12-20T04:25:21Z", "model": "claude-opus-5-5"}),
    ]) + "\n"
    profile = parse_agy_transcript_model(raw, started_at=start, now=now)
    assert set(profile.keys()) == PROFILE_SCHEMA_KEYS
    assert profile["model"] == "claude-opus-5-5"
    assert profile["effort"] is None
    assert profile["source"] == "agy:transcript_planner_response"
    assert profile["observed_at"] == "2026-12-20T04:25:21Z"
    assert profile["freshness"] == "fresh"
    assert profile["reason"] == "effort_not_separately_reported"


def test_parse_agy_transcript_model_fails_closed_on_prestart_future_and_conflict() -> None:
    start = datetime(2026, 12, 19, 19, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 20, 4, 30, 0, tzinfo=timezone.utc)

    # Pre-start rows only -> missing
    pre_only = json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                           "created_at": "2026-12-19T19:09:59Z", "model": "gemini-4-neon-medium"}) + "\n"
    res = parse_agy_transcript_model(pre_only, started_at=start, now=now)
    assert res["model"] is None and res["freshness"] == "unknown" and res["reason"] == "transcript_model_missing"

    # Future timestamp -> fails closed
    future = json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                         "created_at": "2026-12-20T04:30:01Z", "model": "gemini-4-neon-medium"}) + "\n"
    res = parse_agy_transcript_model(future, started_at=start, now=now)
    assert res["model"] is None and res["freshness"] == "unknown" and res["reason"] == "future_transcript_timestamp"

    # Conflicting models at same latest timestamp -> fails closed
    conflict = "\n".join([
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": "2026-12-20T04:25:21Z", "model": "gemini-4-neon-medium"}),
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": "2026-12-20T04:25:21Z", "model": "claude-opus-5-5"}),
    ]) + "\n"
    res = parse_agy_transcript_model(conflict, started_at=start, now=now)
    assert res["model"] is None and res["freshness"] == "unknown" and res["reason"] == "conflicting_transcript_models"

    # Duplicate JSON keys -> rejected via _loads_strict
    dup = '{"type":"PLANNER_RESPONSE","source":"MODEL","status":"DONE","created_at":"2026-12-20T04:25:21Z","model":"a","model":"b"}\n'
    res = parse_agy_transcript_model(dup, started_at=start, now=now)
    assert res["model"] is None and res["freshness"] == "unknown" and res["reason"] == "transcript_json_invalid"


def test_parse_agy_transcript_model_fails_closed_on_malformed_tail_and_preserves_bounded_tail(tmp_path: Path) -> None:
    from tools.wd_agy_capacity import _read_plain_bounded_file

    start = datetime(2026, 12, 19, 19, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 20, 4, 30, 0, tzinfo=timezone.utc)
    valid_row = json.dumps({
        "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
        "created_at": "2026-12-19T19:10:20Z", "model": "gemini-4-neon-medium",
    })

    # Malformed tail after a valid row must fail closed (never return stale earlier model).
    for bad_tail in (
        "{broken_tail",
        '{"type":"PLANNER_RESPONSE","source":"MODEL","status":"DONE","created_at":"2026-12-20T04:25:21Z","model":"a","model":"b"}',
        '["non-object-row"]',
    ):
        res = parse_agy_transcript_model(f"{valid_row}\n{bad_tail}\n", started_at=start, now=now)
        assert res["model"] is None and res["freshness"] == "unknown" and res["reason"] == "transcript_json_invalid"

    # Bounded tail read still drops a partial leading line cleanly and accepts valid newer tail.
    tr_file = tmp_path / "transcript.jsonl"
    padding = json.dumps({"type": "USER_INPUT", "source": "USER", "status": "DONE",
                          "created_at": "2026-12-19T19:10:05Z", "content": "x" * 200}) + "\n"
    tr_file.write_text(padding * 4 + valid_row + "\n", encoding="utf-8")
    bounded = _read_plain_bounded_file(tr_file, max_bytes=350)
    assert bounded is not None
    ok = parse_agy_transcript_model(bounded, started_at=start, now=now)
    assert ok["freshness"] == "fresh" and ok["model"] == "gemini-4-neon-medium"

    # Malformed newer line inside bounded tail still fails closed.
    tr_file.write_text(padding * 4 + valid_row + "\n{truncated_newer_row\n", encoding="utf-8")
    bounded_bad = _read_plain_bounded_file(tr_file, max_bytes=350)
    assert bounded_bad is not None
    bad = parse_agy_transcript_model(bounded_bad, started_at=start, now=now)
    assert bad["model"] is None and bad["freshness"] == "unknown" and bad["reason"] == "transcript_json_invalid"


def test_parse_agy_transcript_model_splits_jsonl_on_lf_only_preserving_raw_u2028() -> None:
    start = datetime(2026, 12, 19, 19, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 12, 20, 4, 30, 0, tzinfo=timezone.utc)
    user_u2028 = json.dumps(
        {
            "type": "USER_INPUT",
            "source": "USER",
            "status": "DONE",
            "created_at": "2026-12-19T19:10:12Z",
            "content": "before\u2028middle\u2029after",
        },
        ensure_ascii=False,
    )
    model_row = json.dumps(
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "created_at": "2026-12-19T19:10:20Z",
            "model": "gemini-4-neon-medium",
        },
        ensure_ascii=False,
    )
    ok = parse_agy_transcript_model(f"{user_u2028}\n{model_row}\n", started_at=start, now=now)
    assert ok["freshness"] == "fresh"
    assert ok["model"] == "gemini-4-neon-medium"
    assert ok["effort"] is None

    # Malformed row after a valid U+2028-containing transcript still fails closed.
    bad = parse_agy_transcript_model(f"{user_u2028}\n{model_row}\n{{broken\n", started_at=start, now=now)
    assert bad["model"] is None and bad["freshness"] == "unknown" and bad["reason"] == "transcript_json_invalid"
