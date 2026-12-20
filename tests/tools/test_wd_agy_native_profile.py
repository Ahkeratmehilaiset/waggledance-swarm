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


def test_native_observed_model_never_promotes_requested_override(worker_log):
    start, _path = worker_log
    now = start + timedelta(minutes=5)
    # Log has only selected_model_override and no bound conversation/transcript.
    assert agy.read_native_profile(22768, start.isoformat(), now=now)["model"] == "Gemini 4 Neon (High)"
    assert agy.read_native_observed_model(22768, start.isoformat(), now=now) is None


def test_native_observed_model_binds_pid_to_transcript_and_fails_closed(worker_log):
    import json

    start, path = worker_log
    now = start + timedelta(minutes=10)
    conv_id = "aec914d8-5d9f-4738-9361-3c4e141ce457"
    with path.open("ab") as stream:
        stream.write(
            f"I1207 08:32:27.100000  405 server.go:1555] Created conversation {conv_id} (backend=BACKEND_TYPE_UNSPECIFIED)\n".encode("utf-8")
        )

    # Conversation bound in cli log, but transcript.jsonl missing -> None (no override promotion)
    assert agy.read_native_observed_model(22768, start.isoformat(), now=now) is None

    tr_dir = path.parent.parent / "brain" / conv_id / ".system_generated" / "logs"
    tr_dir.mkdir(parents=True)
    tr_path = tr_dir / "transcript.jsonl"
    turn_ts = (start + timedelta(seconds=30)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    tr_path.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": turn_ts, "model": "gemini-4-neon-medium"}) + "\n",
        encoding="utf-8",
    )

    observed = agy.read_native_observed_model(22768, start.isoformat(), now=now)
    assert observed == {
        "provider": "gemini",
        "native_pid": 22768,
        "conversation_id": conv_id,
        "model": "gemini-4-neon-medium",
        "effort": None,
        "observed_at": turn_ts,
        "source": "agy:transcript_planner_response",
        "reason": "effort_not_separately_reported",
    }

    # Wrong PID or wrong start time -> fail closed
    assert agy.read_native_observed_model(99999, start.isoformat(), now=now) is None
    assert agy.read_native_observed_model(22768, (start - timedelta(days=1)).isoformat(), now=now) is None

    # Conflicting models at same latest timestamp -> fail closed
    with tr_path.open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                        "created_at": turn_ts, "model": "claude-opus-5-5"}) + "\n"
        )
    assert agy.read_native_observed_model(22768, start.isoformat(), now=now) is None


def test_native_observed_model_rejects_turn_before_conversation_binding_and_ambiguity(worker_log):
    import json

    start, path = worker_log
    now = start + timedelta(minutes=10)
    conv_id = "aec914d8-5d9f-4738-9361-3c4e141ce457"
    with path.open("ab") as stream:
        stream.write(
            f"I1207 08:32:27.100000  405 server.go:1555] Created conversation {conv_id} (backend=BACKEND_TYPE_UNSPECIFIED)\n".encode("utf-8")
        )

    tr_dir = path.parent.parent / "brain" / conv_id / ".system_generated" / "logs"
    tr_dir.mkdir(parents=True)
    tr_path = tr_dir / "transcript.jsonl"

    # Turn at +3s (:26) is after process start (:23) but BEFORE conversation creation (:27.1) -> rejected
    before_conv_ts = (start + timedelta(seconds=3)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    tr_path.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": before_conv_ts, "model": "gemini-4-neon-medium"}) + "\n",
        encoding="utf-8",
    )
    assert agy.read_native_observed_model(22768, start.isoformat(), now=now) is None

    # Valid control: turn at +20s (:43) is within the bound conversation interval -> accepted
    after_conv_ts = (start + timedelta(seconds=20)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    tr_path.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": after_conv_ts, "model": "gemini-4-neon-medium"}) + "\n",
        encoding="utf-8",
    )
    observed = agy.read_native_observed_model(22768, start.isoformat(), now=now)
    assert observed is not None and observed["model"] == "gemini-4-neon-medium"

    # Conversation switch to conv_id_2 at :40.0 -> turn at :35.0 rejected, turn at :45.0 accepted
    conv_id_2 = "11111111-2222-3333-4444-555555555555"
    with path.open("ab") as stream:
        stream.write(
            f"I1207 08:32:40.000000  405 conversation_manager.go:1973] Streaming conversation {conv_id_2}\n".encode("utf-8")
        )
    tr2_dir = path.parent.parent / "brain" / conv_id_2 / ".system_generated" / "logs"
    tr2_dir.mkdir(parents=True)
    tr2_path = tr2_dir / "transcript.jsonl"
    pre_switch_ts = (start + timedelta(seconds=12)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    tr2_path.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": pre_switch_ts, "model": "gemini-4-neon-medium"}) + "\n",
        encoding="utf-8",
    )
    assert agy.read_native_observed_model(22768, start.isoformat(), now=now) is None

    post_switch_ts = (start + timedelta(seconds=22)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    tr2_path.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": post_switch_ts, "model": "claude-opus-5-5"}) + "\n",
        encoding="utf-8",
    )
    observed2 = agy.read_native_observed_model(22768, start.isoformat(), now=now)
    assert observed2 is not None and observed2["conversation_id"] == conv_id_2 and observed2["model"] == "claude-opus-5-5"

    # Ambiguous simultaneous conversation IDs at exact same timestamp -> fail closed
    with path.open("ab") as stream:
        stream.write(
            f"I1207 08:32:40.000000  406 conversation_manager.go:1973] Streaming conversation {conv_id}\n".encode("utf-8")
        )
    assert agy.read_native_observed_model(22768, start.isoformat(), now=now) is None
