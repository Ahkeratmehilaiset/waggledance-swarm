# SPDX-License-Identifier: BUSL-1.1
"""Regression tests for bounded MetadataClient.__aexit__ cleanup in bridge_capacity_collector."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import gc
import json
from pathlib import Path
import time
from typing import Any

import pytest

from tools import bridge_capacity_collector as collector
from tools.bridge_capacity_collector import InputError, MetadataClient, MetadataFailure


class _FakeStdin:
    def __init__(self, on_close=None) -> None:
        self.closed = False
        self._on_close = on_close

    def write(self, _data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True
        if self._on_close is not None:
            self._on_close()


class _FakeProcess:
    """Inert fake asyncio subprocess for deterministic cleanup-boundary tests."""

    def __init__(
        self,
        *,
        exit_on_stdin_close: bool = False,
        exit_on_kill: bool = True,
        raise_process_lookup_on_kill: bool = False,
        leave_returncode_none: bool = False,
    ) -> None:
        self._exit_event = asyncio.Event()
        self._exit_on_kill = exit_on_kill
        self._raise_process_lookup_on_kill = raise_process_lookup_on_kill
        self._leave_returncode_none = leave_returncode_none
        self.returncode: int | None = None
        self.kill_calls = 0
        self.wait_calls = 0
        self.stdin = _FakeStdin(on_close=self._handle_stdin_close if exit_on_stdin_close else None)
        self.stdout = None

    def _finish(self, code: int) -> None:
        if not self._leave_returncode_none:
            self.returncode = code
        self._exit_event.set()

    def _handle_stdin_close(self) -> None:
        self._finish(0)

    def kill(self) -> None:
        self.kill_calls += 1
        if self._raise_process_lookup_on_kill:
            self._finish(0)
            raise ProcessLookupError("child already exited")
        if self._exit_on_kill:
            self._finish(-9)

    async def wait(self) -> int | None:
        self.wait_calls += 1
        await self._exit_event.wait()
        return self.returncode


def test_default_cleanup_bounds_are_finite_two_seconds() -> None:
    assert MetadataClient.EXIT_WAIT_TIMEOUT == 2.0
    assert MetadataClient.KILL_REAP_TIMEOUT == 2.0
    client = MetadataClient("unused")
    assert client.exit_wait_timeout == 2.0
    assert client.kill_reap_timeout == 2.0
    assert client.reaped is None
    assert client.cleanup_error is None


def test_clean_exit_on_stdin_close_marks_reaped_without_kill() -> None:
    async def scenario() -> None:
        proc = _FakeProcess(exit_on_stdin_close=True)
        client = MetadataClient("unused", exit_wait_timeout=0.05, kill_reap_timeout=0.05)
        client.process = proc
        result = await client.__aexit__(None, None, None)
        assert result is False
        assert proc.stdin.closed is True
        assert proc.kill_calls == 0
        assert client.reaped is True
        assert client.cleanup_error is None

    asyncio.run(scenario())


def test_stalled_graceful_exit_kills_and_reaps_within_bound() -> None:
    async def scenario() -> None:
        proc = _FakeProcess(exit_on_stdin_close=False, exit_on_kill=True)
        client = MetadataClient("unused", exit_wait_timeout=0.04, kill_reap_timeout=0.04)
        client.process = proc
        started = time.monotonic()
        result = await client.__aexit__(None, None, None)
        elapsed = time.monotonic() - started
        assert result is False
        assert proc.stdin.closed is True
        assert proc.kill_calls == 1
        assert proc.returncode == -9
        assert client.reaped is True
        assert client.cleanup_error is None
        assert elapsed < 1.0

    asyncio.run(scenario())


def test_stalled_post_kill_wait_is_bounded_and_never_reports_live_child_as_reaped() -> None:
    async def scenario() -> None:
        proc = _FakeProcess(exit_on_stdin_close=False, exit_on_kill=False)
        client = MetadataClient("unused", exit_wait_timeout=0.04, kill_reap_timeout=0.04)
        client.process = proc
        started = time.monotonic()
        with pytest.raises(InputError, match="did not exit after kill"):
            await asyncio.wait_for(client.__aexit__(None, None, None), timeout=1.0)
        elapsed = time.monotonic() - started
        assert proc.stdin.closed is True
        assert proc.kill_calls == 1
        assert proc.returncode is None
        assert client.reaped is False
        assert client.cleanup_error == "child_reap_timeout"
        assert elapsed < 1.0

    asyncio.run(scenario())


def test_stalled_post_kill_cleanup_does_not_suppress_original_error() -> None:
    async def scenario() -> None:
        proc = _FakeProcess(exit_on_stdin_close=False, exit_on_kill=False)
        client = MetadataClient("unused", exit_wait_timeout=0.04, kill_reap_timeout=0.04)
        client.process = proc

        async def run_failing_body() -> None:
            try:
                raise MetadataFailure("rate_limited")
            except BaseException as exc:
                suppressed = await client.__aexit__(type(exc), exc, exc.__traceback__)
                if not suppressed:
                    raise

        with pytest.raises(MetadataFailure) as exc_info:
            await asyncio.wait_for(run_failing_body(), timeout=1.0)
        assert exc_info.value.state == "rate_limited"
        assert proc.kill_calls == 1
        assert proc.returncode is None
        assert client.reaped is False
        assert client.cleanup_error == "child_reap_timeout"

    asyncio.run(scenario())


def test_stalled_post_kill_cleanup_does_not_suppress_cancellation() -> None:
    async def scenario() -> None:
        proc = _FakeProcess(exit_on_stdin_close=False, exit_on_kill=False)
        client = MetadataClient("unused", exit_wait_timeout=0.04, kill_reap_timeout=0.04)
        client.process = proc
        body_started = asyncio.Event()
        exited_with_cancel = False

        async def task_body() -> None:
            nonlocal exited_with_cancel
            try:
                body_started.set()
                await asyncio.Future()
            except BaseException as exc:
                exited_with_cancel = isinstance(exc, asyncio.CancelledError)
                suppressed = await client.__aexit__(type(exc), exc, exc.__traceback__)
                if not suppressed:
                    raise

        task = asyncio.create_task(task_body())
        await body_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)
        assert exited_with_cancel is True
        assert proc.kill_calls == 1
        assert client.reaped is False
        assert client.cleanup_error == "child_reap_timeout"

    asyncio.run(scenario())


def test_aenter_failure_with_stalled_post_kill_preserves_original_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_exe = tmp_path / "codex.exe"
    fake_exe.write_bytes(b"")
    proc = _FakeProcess(exit_on_stdin_close=False, exit_on_kill=False)

    async def fake_spawn(*_args: Any, **_kwargs: Any) -> _FakeProcess:
        return proc

    async def fail_request(self: MetadataClient, _method: str, _params: dict) -> dict:
        raise MetadataFailure("auth_required")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(MetadataClient, "_request", fail_request)

    async def scenario() -> None:
        client = MetadataClient(str(fake_exe), exit_wait_timeout=0.04, kill_reap_timeout=0.04)
        with pytest.raises(MetadataFailure) as exc_info:
            await asyncio.wait_for(client.__aenter__(), timeout=1.0)
        assert exc_info.value.state == "auth_required"
        assert proc.kill_calls == 1
        assert client.reaped is False
        assert client.cleanup_error == "child_reap_timeout"

    asyncio.run(scenario())


def test_process_lookup_error_during_kill_still_reaps_cleanly() -> None:
    async def scenario() -> None:
        proc = _FakeProcess(
            exit_on_stdin_close=False,
            exit_on_kill=False,
            raise_process_lookup_on_kill=True,
        )
        client = MetadataClient("unused", exit_wait_timeout=0.04, kill_reap_timeout=0.04)
        client.process = proc
        result = await client.__aexit__(None, None, None)
        assert result is False
        assert proc.kill_calls == 1
        assert client.reaped is True
        assert client.cleanup_error is None

    asyncio.run(scenario())


def test_wait_returning_without_returncode_is_never_marked_reaped() -> None:
    async def scenario() -> None:
        proc = _FakeProcess(
            exit_on_stdin_close=True,
            leave_returncode_none=True,
        )
        client = MetadataClient("unused", exit_wait_timeout=0.04, kill_reap_timeout=0.04)
        client.process = proc
        with pytest.raises(InputError, match="did not exit"):
            await client.__aexit__(None, None, None)
        assert client.reaped is False
        assert client.cleanup_error == "child_returncode_missing"

    asyncio.run(scenario())


def test_scheduled_main_preserves_prior_sample_as_superseded_when_cleanup_stalls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "observations.sqlite"
    fake_exe = tmp_path / "codex.exe"
    fake_exe.write_bytes(b"")

    now = datetime.now(timezone.utc)
    prior_obs = {
        "schema": "wd.capacity-observation.v1",
        "provider": "codex",
        "source_ref": "codex:account/rateLimits/read",
        "collection_started_at": (now - timedelta(minutes=2)).isoformat(),
        "observed_at": (now - timedelta(minutes=2)).isoformat(),
        "auth_context_id": "a" * 64,
        "account_pool": None,
        "pool_identity_state": "unverified_auth_context",
        "account_type": "chatgpt",
        "plan_type": "pro",
        "payload": {
            "rateLimitsByLimitId": {
                "codex": {
                    "limitId": "codex",
                    "rateLimitReachedType": None,
                    "primary": {
                        "usedPercent": 35,
                        "resetsAt": int((now + timedelta(days=2)).timestamp()),
                        "windowDurationMins": 10080,
                    },
                    "secondary": None,
                }
            }
        },
        "catalog": [],
        "quota_freshness_basis": "provider_metadata_request",
        "execution_allowed": False,
    }
    collector.save_observation(store, prior_obs)

    proc_holder: list[_FakeProcess] = []

    class _StalledCleanupClient(MetadataClient):
        def __init__(self, executable: str, timeout: float = 30) -> None:
            super().__init__(executable, timeout=timeout, exit_wait_timeout=0.04, kill_reap_timeout=0.04)

        async def __aenter__(self) -> "_StalledCleanupClient":
            p = _FakeProcess(exit_on_stdin_close=False, exit_on_kill=False)
            proc_holder.append(p)
            self.process = p
            return self

    async def fake_collect_codex(_client: MetadataClient, _auth_context: str, **_kwargs: Any) -> dict:
        return dict(prior_obs, observed_at=datetime.now(timezone.utc).isoformat())

    monkeypatch.setattr(collector, "MetadataClient", _StalledCleanupClient)
    monkeypatch.setattr(collector, "collect_codex", fake_collect_codex)

    rc = collector.main(
        ["--provider", "codex", "--store", str(store), "--scheduled", "--codex-executable", str(fake_exe)]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert out["reason"] == "collection_failed"
    assert out["availability_state"] == "unknown"
    assert len(proc_holder) == 1
    assert proc_holder[0].kill_calls == 1

    st = collector.status(store, now=datetime.now(timezone.utc))
    assert st["failed_providers"] == ["codex"]
    codex_rows = [o for o in st["observations"] if o["provider"] == "codex"]
    assert len(codex_rows) == 1
    assert codex_rows[0]["freshness"] == "superseded_by_collection_failure"
    assert codex_rows[0]["quota_state"] == "unknown"
    assert len(codex_rows[0]["quota_windows"]) == 1
    gc.collect()


def test_kill_permission_error_preserves_original_error_and_cancellation_and_fails_on_normal_path() -> None:
    class _DeniedKillProc(_FakeProcess):
        def kill(self) -> None:
            self.kill_calls += 1
            raise PermissionError("inert denied termination")

    async def scenario() -> None:
        # 1. During exception unwind: original ValueError preserved, reaped=False
        proc_err = _DeniedKillProc(exit_on_stdin_close=False, exit_on_kill=False)
        client_err = MetadataClient("unused", exit_wait_timeout=0.02, kill_reap_timeout=0.02)
        client_err.process = proc_err

        async def run_value_error() -> None:
            try:
                raise ValueError("original")
            except ValueError as exc:
                suppressed = await client_err.__aexit__(type(exc), exc, exc.__traceback__)
                if not suppressed:
                    raise

        with pytest.raises(ValueError, match="original"):
            await run_value_error()
        assert proc_err.kill_calls == 1
        assert client_err.reaped is False
        assert client_err.cleanup_error == "child_kill_failed"

        # 2. During cancellation unwind: CancelledError preserved, reaped=False
        proc_cancel = _DeniedKillProc(exit_on_stdin_close=False, exit_on_kill=False)
        client_cancel = MetadataClient("unused", exit_wait_timeout=0.02, kill_reap_timeout=0.02)
        client_cancel.process = proc_cancel
        started = asyncio.Event()

        async def task_body() -> None:
            try:
                started.set()
                await asyncio.Future()
            except BaseException as exc:
                suppressed = await client_cancel.__aexit__(type(exc), exc, exc.__traceback__)
                if not suppressed:
                    raise

        task = asyncio.create_task(task_body())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)
        assert proc_cancel.kill_calls == 1
        assert client_cancel.reaped is False
        assert client_cancel.cleanup_error == "child_kill_failed"

        # 3. Normal path (exc_type is None): signals failure via InputError, reaped=False
        proc_ok = _DeniedKillProc(exit_on_stdin_close=False, exit_on_kill=False)
        client_ok = MetadataClient("unused", exit_wait_timeout=0.02, kill_reap_timeout=0.02)
        client_ok.process = proc_ok
        with pytest.raises(InputError, match="kill failed"):
            await client_ok.__aexit__(None, None, None)
        assert proc_ok.kill_calls == 1
        assert client_ok.reaped is False
        assert client_ok.cleanup_error == "child_kill_failed"

    asyncio.run(scenario())


def test_wait_oserror_preserves_original_error_and_cancellation_and_fails_on_normal_path() -> None:
    class _FailingWaitProc(_FakeProcess):
        def __init__(self, *, fail_first_only: bool = False) -> None:
            super().__init__(exit_on_stdin_close=False, exit_on_kill=True)
            self._fail_first_only = fail_first_only

        async def wait(self) -> int | None:
            self.wait_calls += 1
            if not self._fail_first_only or self.wait_calls == 1:
                raise OSError("inert wait failure")
            await self._exit_event.wait()
            return self.returncode

    async def scenario() -> None:
        # 1. Both graceful and post-kill wait raise OSError during ValueError unwind:
        #    kill() is still attempted, original ValueError propagates, reaped=False.
        proc_err = _FailingWaitProc(fail_first_only=False)
        proc_err._exit_on_kill = False
        client_err = MetadataClient("unused", exit_wait_timeout=0.02, kill_reap_timeout=0.02)
        client_err.process = proc_err

        async def run_value_error() -> None:
            try:
                raise ValueError("original_wait")
            except ValueError as exc:
                suppressed = await client_err.__aexit__(type(exc), exc, exc.__traceback__)
                if not suppressed:
                    raise

        with pytest.raises(ValueError, match="original_wait"):
            await run_value_error()
        assert proc_err.kill_calls == 1
        assert proc_err.wait_calls == 2
        assert client_err.reaped is False
        assert client_err.cleanup_error == "child_wait_failed"

        # 2. Both waits raise OSError during cancellation unwind: CancelledError preserved, reaped=False.
        proc_cancel = _FailingWaitProc(fail_first_only=False)
        proc_cancel._exit_on_kill = False
        client_cancel = MetadataClient("unused", exit_wait_timeout=0.02, kill_reap_timeout=0.02)
        client_cancel.process = proc_cancel
        started = asyncio.Event()

        async def task_body() -> None:
            try:
                started.set()
                await asyncio.Future()
            except BaseException as exc:
                suppressed = await client_cancel.__aexit__(type(exc), exc, exc.__traceback__)
                if not suppressed:
                    raise

        task = asyncio.create_task(task_body())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.0)
        assert proc_cancel.kill_calls == 1
        assert client_cancel.reaped is False
        assert client_cancel.cleanup_error == "child_wait_failed"

        # 3. Normal path (exc_type is None): wait OSError signals failure via InputError, reaped=False.
        proc_norm = _FailingWaitProc(fail_first_only=False)
        proc_norm._exit_on_kill = False
        client_norm = MetadataClient("unused", exit_wait_timeout=0.02, kill_reap_timeout=0.02)
        client_norm.process = proc_norm
        with pytest.raises(InputError, match="wait failed"):
            await client_norm.__aexit__(None, None, None)
        assert proc_norm.kill_calls == 1
        assert client_norm.reaped is False
        assert client_norm.cleanup_error == "child_wait_failed"

        # 4. First wait raises OSError, then kill() + second wait succeed cleanly -> reaped=True.
        proc_recover = _FailingWaitProc(fail_first_only=True)
        client_recover = MetadataClient("unused", exit_wait_timeout=0.02, kill_reap_timeout=0.02)
        client_recover.process = proc_recover
        result = await client_recover.__aexit__(None, None, None)
        assert result is False
        assert proc_recover.kill_calls == 1
        assert proc_recover.wait_calls == 2
        assert client_recover.reaped is True
        assert client_recover.cleanup_error is None

    asyncio.run(scenario())
