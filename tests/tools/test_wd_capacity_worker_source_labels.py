# SPDX-License-Identifier: BUSL-1.1
"""Isolated offline tests for worker evidence reason labels (Grok plan & Gemini model/effort)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from jsonschema import Draft202012Validator
import pytest

from tools import wd_agy_capacity as agy_cap
from tools import wd_capacity_lane_view as lane_view
from tools import wd_grok_capacity as grok_cap

ROOT = Path(__file__).resolve().parents[2]
REBOOT = ROOT / "ops/windows/reboot"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
PLAN_UNSUPPORTED_STDERR = (FIXTURES / "grok_usage_plan_exit_1.txt").read_text(encoding="utf-8")
SESSION_JSON = (FIXTURES / "grok_usage_session_grok-4.7-build.json").read_text(encoding="utf-8")

ROSTER = lane_view.roster_from(
    json.loads((REBOOT / "wd-fleet.json").read_bytes()),
    json.loads((REBOOT / "wd-worker-lanes.json").read_bytes()),
)
POOLS = json.loads((REBOOT / "wd-capacity-pools.json").read_bytes())
VALIDATOR = Draft202012Validator(
    json.loads((REBOOT / "wd-capacity-lane-view.schema.json").read_bytes()),
    format_checker=Draft202012Validator.FORMAT_CHECKER,
)

NOW_DT = datetime(2026, 12, 8, 16, 30, tzinfo=timezone.utc)
NOW = NOW_DT.isoformat().replace("+00:00", "Z")
START = (NOW_DT - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
STALE = (NOW_DT - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
RESET = (NOW_DT + timedelta(days=3)).isoformat().replace("+00:00", "Z")
SESSION_ID = "01a24f34-1a37-7ba2-849a-f93ec6d712b2"


def _project(*summaries, workers=(), lane=None):
    status = {
        "schema": "wd.capacity-status.v1",
        "observed_at": NOW,
        "execution_allowed": False,
        "observations": [],
        "worker_observations": list(workers),
    }
    doc = lane_view.project({"status": status, "summaries": list(summaries)}, ROSTER, POOLS, lane)
    VALIDATOR.validate(doc)
    return doc


def _grok_window(used=35, source="grok-usage-probe"):
    return {
        "limit_id": "grok",
        "name": "weekly",
        "duration_minutes": 10080,
        "used_percent": used,
        "remaining_percent": 100 - used,
        "resets_at_utc": RESET,
        "provider_observed_at": None,
        "received_at": NOW,
        "source": source,
        "freshness": "fresh",
        "state": "active",
        "reason": None,
    }


# ---------------------------------------------------------------- Grok plan source reason labels

def test_grok_classify_plan_source_reason_distinguishes_unsupported_temp_generic_and_ok():
    # Real Grok CLI refusal text establishes scheduled_plan_unsupported
    assert grok_cap.classify_plan_source_reason(1, "", PLAN_UNSUPPORTED_STDERR) == "scheduled_plan_unsupported"

    # Transient daemon/service/timeout errors are temporarily unavailable, NEVER unsupported
    for transient in (
        "Error: background service unavailable; no background leader listed",
        "Error: grok daemon is not running",
        "Error: failed to connect to background daemon",
        "request timed out waiting for daemon",
        "HTTP 503 service unavailable, try again",
        "HTTP 429 too many requests",
        "Error: status code 503",
    ):
        assert grok_cap.classify_plan_source_reason(1, "", transient) == "plan_temporarily_unavailable"

    # Generic exit-1 error or paths containing bare digits/words (429/503/daemon) remain fail-closed plan_read_failed
    for generic in (
        "Error: unexpected internal failure",
        "Error: failed reading C:\\tmp\\429\\503\\daemon_logs\\profile.json",
        "Error: authentication required",
        "",
    ):
        assert grok_cap.classify_plan_source_reason(1, "", generic) == "plan_read_failed"

    # Real valid plan JSON on exit 0 stays ok
    valid_json = json.dumps({"windows": [{"used_percent": 22, "resets_at": RESET}]})
    assert grok_cap.classify_plan_source_reason(0, valid_json, "") == "ok"


def test_read_grok_usage_records_plan_source_reason_without_breaking_probe_reason():
    def _run(stderr_text):
        return grok_cap.read_grok_usage(
            SESSION_ID,
            runner=lambda argv: (1, "", stderr_text) if argv == ["grok", "usage", "--json"] else (0, SESSION_JSON, ""),
            now=NOW_DT,
        )

    unsup = _run(PLAN_UNSUPPORTED_STDERR)
    assert unsup["reason"] == "plan_read_failed"
    assert unsup["plan"]["source_reason"] == "scheduled_plan_unsupported"

    temp = _run("Error: no background leader running; connection refused")
    assert temp["reason"] == "plan_read_failed"
    assert temp["plan"]["source_reason"] == "plan_temporarily_unavailable"

    generic = _run("Error: exit 1")
    assert generic["reason"] == "plan_read_failed"
    assert generic["plan"]["source_reason"] == "plan_read_failed"


def test_projection_labels_grok_unsupported_only_with_evidence_and_preserves_real_observations():
    # 1. Evidenced CLI unsupported stderr -> scheduled_plan_unsupported
    doc_unsup = _project(
        workers=[{
            "lane": "grok-build-1", "provider": "grok", "windows": [],
            "reason": "plan_read_failed", "plan_stderr": PLAN_UNSUPPORTED_STDERR,
        }],
        lane="grok-build-1",
    )
    assert doc_unsup["pools"][0]["reason"] == "scheduled_plan_unsupported"
    assert doc_unsup["pools"][0]["windows"] == []

    # 2. Bare plan_read_failed with NO source evidence -> never relabeled unsupported
    doc_bare = _project(
        workers=[{"lane": "grok-build-1", "provider": "grok", "windows": [], "reason": "plan_read_failed"}],
        lane="grok-build-1",
    )
    assert doc_bare["pools"][0]["reason"] == "plan_read_failed"

    # 3. Temporarily unavailable (usage_timeout / collection_pending / transient stderr)
    for worker_row in (
        {"lane": "grok-build-1", "provider": "grok", "windows": [], "reason": "usage_timeout"},
        {"lane": "grok-build-1", "provider": "grok", "windows": [], "reason": "collection_pending"},
        {"lane": "grok-build-1", "provider": "grok", "windows": [], "reason": "plan_read_failed",
         "plan_stderr": "Error: background service timed out"},
    ):
        doc_temp = _project(workers=[worker_row], lane="grok-build-1")
        assert doc_temp["pools"][0]["reason"] == "plan_temporarily_unavailable"
        assert doc_temp["pools"][0]["windows"] == []

    # 4. billing_log_unavailable keeps its own label (not relabeled as plan_temporarily_unavailable)
    doc_billing_err = _project(
        workers=[{"lane": "grok-build-1", "provider": "grok", "windows": [], "reason": "billing_log_unavailable"}],
        lane="grok-build-1",
    )
    assert doc_billing_err["pools"][0]["reason"] == "billing_log_unavailable"

    # 5. Real Grok plan observation is preserved untouched
    win = _grok_window(used=28, source="grok-usage-probe")
    doc_real = _project(
        workers=[{"lane": "grok-build-1", "provider": "grok", "observed_at": NOW, "windows": [win], "reason": None}],
        lane="grok-build-1",
    )
    assert doc_real["pools"][0]["reason"] is None
    assert doc_real["pools"][0]["windows"] == [win]


def test_apply_grok_billing_preserves_real_billing_window_and_classifies_plan_evidence():
    billing_win = _grok_window(used=42, source="grok:billing_log")
    billing = {
        "provider": "grok", "lane": "grok-build-1", "source": "grok:billing_log",
        "observed_at": NOW, "windows": [billing_win], "reason": None,
    }
    status = {
        "schema": "wd.capacity-status.v1",
        "observed_at": NOW,
        "execution_allowed": False,
        "observations": [],
        "worker_observations": [{
            "provider": "grok", "lane": "grok-build-1", "windows": [],
            "reason": "plan_read_failed", "plan_stderr": PLAN_UNSUPPORTED_STDERR,
            "last_attempt": (NOW_DT + timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
        }],
    }
    lane_view.apply_grok_billing(status, billing, datetime.fromisoformat(START), NOW_DT)
    doc = lane_view.project({"status": status, "summaries": []}, ROSTER, POOLS, "grok-build-1")
    VALIDATOR.validate(doc)
    pool = doc["pools"][0]
    assert pool["windows"] == [billing_win]
    assert pool["reason"] == "scheduled_plan_unsupported"


# ---------------------------------------------------------------- Gemini model/effort not exposed vs unobserved

def test_gemini_distinguishes_unobserved_from_observed_not_exposed_and_retains_native_override():
    # 1. Unobserved Gemini lane (no process ancestry summary) -> all three stay no_observation
    doc_unobs = _project(lane="gemini-build-1")
    lane_unobs = doc_unobs["lanes"][0]
    assert lane_unobs["requested"]["reason"] == "no_observation"
    assert lane_unobs["read_back"]["reason"] == "no_observation"
    assert lane_unobs["effective"]["reason"] == "no_observation"
    assert lane_unobs["requested"]["model"] is None
    assert lane_unobs["effective"]["model"] is None

    # 2. Running Gemini process observed, no native profile record yet -> stays unknown (no_observation)
    #    until native evidence supports a limitation.
    summary_no_override = {
        "agent": "gemini-build-1", "provider": "gemini",
        "identity_state": "observed_process_ancestry", "native_pid": 1234,
        "native_process_start_utc": START,
    }
    doc_no_ovr = _project(summary_no_override, lane="gemini-build-1")
    lane_no_ovr = doc_no_ovr["lanes"][0]
    assert lane_no_ovr["requested"]["model"] is None
    assert lane_no_ovr["requested"]["reason"] == "no_observation"
    assert lane_no_ovr["read_back"]["model"] is None
    assert lane_no_ovr["read_back"]["effort"] is None
    assert lane_no_ovr["read_back"]["reason"] == "no_observation"
    assert lane_no_ovr["effective"]["reason"] == "no_observation"

    # 3. Running Gemini process with actual native selected_model_override evidence:
    #    retains requested model + timestamp, marks effort_not_exposed, and never promotes to effective.
    summary_override = dict(
        summary_no_override,
        observed_model="Gemini 4 Neon (High)",
        profile_observed_at=NOW,
        profile_source="agy:selected_model_override",
    )
    doc_ovr = _project(summary_override, lane="gemini-build-1")
    lane_ovr = doc_ovr["lanes"][0]
    assert lane_ovr["requested"]["model"] == "Gemini 4 Neon (High)"
    assert lane_ovr["requested"]["effort"] is None
    assert lane_ovr["requested"]["source"] == "agy:selected_model_override"
    assert lane_ovr["requested"]["observed_at"] == NOW
    assert lane_ovr["requested"]["freshness"] == "fresh"
    assert lane_ovr["requested"]["reason"] == "effort_not_exposed"
    assert lane_ovr["read_back"]["model"] is None
    assert lane_ovr["read_back"]["reason"] == "model_and_effort_not_exposed"
    assert lane_ovr["effective"]["model"] is None
    assert lane_ovr["effective"]["reason"] == "model_and_effort_not_exposed"


def test_gemini_stream_init_retains_model_evidence_with_effort_not_exposed_and_stale_handling():
    summary_stream = {
        "agent": "gemini-build-1", "provider": "gemini",
        "identity_state": "observed_process_ancestry", "native_pid": 5678,
        "native_process_start_utc": START,
        "observed_model": "gemini-4-neon",
        "profile_observed_at": NOW,
        "profile_source": "agy:stream_json_init",
    }
    doc_fresh = _project(summary_stream, lane="gemini-build-1")
    lane_fresh = doc_fresh["lanes"][0]
    assert lane_fresh["read_back"]["model"] == "gemini-4-neon"
    assert lane_fresh["read_back"]["effort"] is None
    assert lane_fresh["read_back"]["source"] == "agy:stream_json_init"
    assert lane_fresh["read_back"]["reason"] == "effort_not_exposed"
    assert lane_fresh["effective"]["model"] == "gemini-4-neon"
    assert lane_fresh["effective"]["effort"] is None
    assert lane_fresh["effective"]["reason"] == "effort_not_exposed"

    # Stale stream-init read-back retains dated read_back model while effective stays stale_read_back
    doc_stale = _project(dict(summary_stream, profile_observed_at=STALE), lane="gemini-build-1")
    lane_stale = doc_stale["lanes"][0]
    assert lane_stale["read_back"]["model"] == "gemini-4-neon"
    assert lane_stale["read_back"]["freshness"] == "stale"
    assert lane_stale["read_back"]["reason"] == "effort_not_exposed"
    assert lane_stale["effective"]["model"] is None
    assert lane_stale["effective"]["reason"] == "stale_read_back"


# ---------------------------------------------------------------- End-to-end installed scheduler -> SQLite -> lane view

def _make_worker_fixture(tmp_path: Path, body: str) -> str:
    """Create an offline executable fixture invoked as `[executable, 'usage', '--json']`."""
    if os.name == "nt":
        (tmp_path / "usage").write_text(
            "import sys\nassert sys.argv[1:] == ['--json']\n" + body,
            encoding="utf-8",
        )
        return sys.executable
    script = tmp_path / "grok.exe"
    script.write_text(
        "#!" + sys.executable + "\nimport sys\nassert sys.argv.pop(1) == 'usage'\n"
        "assert sys.argv[1:] == ['--json']\n" + body,
        encoding="utf-8",
    )
    script.chmod(0o700)
    return str(script)


@pytest.mark.parametrize(
    "stderr_text,expected_reason",
    [
        (PLAN_UNSUPPORTED_STDERR, "scheduled_plan_unsupported"),
        ("Error: grok background service is not running; no background leader", "plan_temporarily_unavailable"),
        ("Error: failed to connect to daemon: connection refused", "plan_temporarily_unavailable"),
        ("Error: failed reading C:\\tmp\\429\\503\\daemon_logs\\item.json", "plan_read_failed"),
        ("Error: unexpected exit", "plan_read_failed"),
    ],
)
def test_installed_scheduler_sqlite_lane_view_classifies_grok_without_storing_stderr(
    tmp_path: Path, stderr_text: str, expected_reason: str
):
    executable = _make_worker_fixture(
        tmp_path,
        f"sys.stderr.write({stderr_text!r})\nsys.exit(1)\n",
    )
    store = tmp_path / "observer.sqlite"
    base = [
        sys.executable, "-E", "-s", "-S", "-B",
        str(ROOT / "tools/bridge_capacity_collector.py"),
        "--store", str(store),
    ]
    capture = subprocess.run(
        base + ["--worker-usage", "grok", "--worker-executable", executable],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert capture.returncode == 0, (capture.stdout, capture.stderr)
    capture_doc = json.loads(capture.stdout)
    assert capture_doc == {"provider": "grok", "state": expected_reason, "execution_allowed": False}

    # Verify SQLite stores ONLY the bounded reason token and NEVER raw stderr.
    with sqlite3.connect(store) as db:
        rows = db.execute("SELECT provider, data, reason FROM worker_usage").fetchall()
    assert rows == [("grok", None, expected_reason)]
    assert stderr_text.strip() not in json.dumps(rows)

    read = subprocess.run(base + ["--status"], cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert read.returncode == 0, read.stderr
    assert stderr_text.strip() not in read.stdout
    status_doc = json.loads(read.stdout)
    worker_row, = status_doc["worker_observations"]
    assert worker_row["provider"] == "grok"
    assert worker_row["reason"] == expected_reason
    assert worker_row["windows"] == []

    view = lane_view.project({"status": status_doc, "summaries": []}, ROSTER, POOLS, "grok-build-1")
    VALIDATOR.validate(view)
    assert view["pools"][0]["reason"] == expected_reason
    assert view["pools"][0]["windows"] == []


def test_installed_scheduler_preserves_real_grok_windows_and_discards_exit0_stderr(tmp_path: Path):
    future_reset = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat().replace("+00:00", "Z")
    payload = json.dumps({"windows": [{"used_percent": 31, "resets_at": future_reset}]})
    noisy_stderr = "diagnostic warning: should never be stored"
    executable = _make_worker_fixture(
        tmp_path,
        f"sys.stderr.write({noisy_stderr!r})\nsys.stdout.write({payload!r})\nsys.exit(0)\n",
    )
    store = tmp_path / "observer.sqlite"
    base = [
        sys.executable, "-E", "-s", "-S", "-B",
        str(ROOT / "tools/bridge_capacity_collector.py"),
        "--store", str(store),
    ]
    capture = subprocess.run(
        base + ["--worker-usage", "grok", "--worker-executable", executable],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert capture.returncode == 0, (capture.stdout, capture.stderr)
    assert json.loads(capture.stdout) == {"provider": "grok", "state": "observed", "execution_allowed": False}

    read = subprocess.run(base + ["--status"], cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert read.returncode == 0, read.stderr
    assert noisy_stderr not in read.stdout
    status_doc = json.loads(read.stdout)
    view = lane_view.project({"status": status_doc, "summaries": []}, ROSTER, POOLS, "grok-build-1")
    VALIDATOR.validate(view)
    pool = view["pools"][0]
    assert pool["reason"] is None
    assert len(pool["windows"]) == 1
    assert pool["windows"][0]["used_percent"] == 31
    assert pool["windows"][0]["remaining_percent"] == 69


def test_read_usage_json_bounds_stderr_and_rejects_raw_classifier_output():
    class _FakeProc:
        def __init__(self, stdout_bytes: bytes, stderr_bytes: bytes, returncode: int = 1):
            self.stdout = io.BytesIO(stdout_bytes)
            self.stderr = io.BytesIO(stderr_bytes)
            self.returncode = returncode
            self.killed = False

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.killed = True

    # 1. Classifier returning raw text (spaces/punctuation) is rejected -> fail closed to nonzero_exit.
    raw_bytes, err = agy_cap.read_usage_json(
        "grok.exe",
        popen=lambda cmd, **kw: _FakeProc(b"", b"secret raw stderr", returncode=1),
        classify_nonzero_exit=lambda code, out, serr: "raw stderr with spaces",
    )
    assert raw_bytes == b""
    assert err == "nonzero_exit"

    # 2. Runaway stderr past max_bytes kills child and fails closed as payload_too_large.
    runaway = _FakeProc(b"", b"E" * (4096 + 10), returncode=1)
    raw_bytes, err = agy_cap.read_usage_json(
        "grok.exe",
        max_bytes=4096,
        popen=lambda cmd, **kw: runaway,
        classify_nonzero_exit=grok_cap.classify_plan_nonzero_exit,
    )
    assert raw_bytes == b""
    assert err == "payload_too_large"
    assert runaway.killed is True

    # 3. Open stderr writer past timeout returns timeout promptly without blocking.
    r_fd, w_fd = os.pipe()
    err_reader = os.fdopen(r_fd, "rb")

    class _OpenStderrProc:
        def __init__(self):
            self.stdout = io.BytesIO(b"")
            self.stderr = err_reader
            self.returncode = 1
            self.killed = False

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.killed = True

    proc = _OpenStderrProc()
    try:
        t0 = time.monotonic()
        raw_bytes, err = agy_cap.read_usage_json(
            "grok.exe",
            timeout_seconds=0.05,
            popen=lambda cmd, **kw: proc,
            classify_nonzero_exit=grok_cap.classify_plan_nonzero_exit,
        )
        elapsed = time.monotonic() - t0
        assert raw_bytes == b""
        assert err == "timeout"
        assert proc.killed is True
        assert elapsed < 0.5
    finally:
        os.close(w_fd)
