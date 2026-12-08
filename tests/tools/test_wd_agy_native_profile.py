from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tools import wd_agy_capacity as agy


@pytest.fixture
def worker_log(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    start = datetime(2026, 12, 7, 8, 32, 23).astimezone()
    directory = tmp_path / ".gemini" / "antigravity-cli" / "log"
    directory.mkdir(parents=True)
    path = directory / "cli-20261207_083224.log"
    path.write_text(
        'I1207 08:32:24.682281   25 server.go:2980] Starting language server process with pid 22768\n'
        'I1207 08:32:26.850898  324 model_config_manager.go:375] Propagating selected model override to backend: label="Gemini 4 Neon (High)"\n',
        encoding="utf-8")
    return start, path


def test_native_override_is_pid_and_start_bound_and_retains_native_time(worker_log):
    start, path = worker_log
    now = start + timedelta(days=1)
    result = agy.read_native_profile(22768, start.isoformat(), now=now)
    assert result == dict(provider="gemini", native_pid=22768, model="Gemini 4 Neon (High)", effort=None,
                          source="agy:selected_model_override",
                          observed_at=(start + timedelta(seconds=3.850898)).astimezone(timezone.utc).isoformat())
    assert agy.read_native_profile(7, start.isoformat(), now=now) is None
    assert agy.read_native_profile(22768, (start - timedelta(days=1)).isoformat(), now=now) is None
    duplicate = path.with_name("cli-20261207_083225.log")
    duplicate.write_bytes(path.read_bytes())
    assert agy.read_native_profile(22768, start.isoformat(), now=now) is None


def test_native_override_does_not_reuse_label_after_clear_or_invalid_time(worker_log):
    start, path = worker_log
    content = path.read_bytes()
    for when, label in ((b'08:32:28.000000', b'""'), (b'07:00:00.000000', b'"Earlier"')):
        path.write_bytes(content + b'I1207 ' + when +
                         b'  99 model_config_manager.go:375] Propagating selected model override to backend: label=' +
                         label + b'\n')
        assert agy.read_native_profile(22768, start.isoformat(), now=start + timedelta(minutes=5)) is None


def test_growing_log_requires_override_in_bounded_tail(worker_log):
    start, path = worker_log
    with path.open("ab") as stream:
        stream.write(b"ordinary diagnostic\n" * 140000)
    now = start + timedelta(minutes=5)
    assert agy.read_native_profile(22768, start.isoformat(), now=now) is None
    with path.open("ab") as stream:
        stream.write(b'I1207 08:32:39.123456  9 model_config_manager.go:375] '
                     b'Propagating selected model override to backend: label="Gemini 4 Neon (High)"\n')
    assert agy.read_native_profile(22768, start.isoformat(), now=now)["model"] == "Gemini 4 Neon (High)"
