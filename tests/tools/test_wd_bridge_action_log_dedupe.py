"""Contract checks for the action log's outcome keys and rolling time windows."""
import pytest

from test_wd_bridge_action_log import HEAD_A, HEAD_B, SHELLS, log_lines, row


@pytest.fixture(params=SHELLS or [pytest.param(None, marks=pytest.mark.skip(reason="PowerShell required"))])
def shell(request):
    return request.param


def test_retries_do_not_replace_first_observation_or_merge_distinct_keys(shell):
    reviewer = "claude-rco-1"
    peer = "claude-rco-2"
    author_task = "fable-5/feature"
    head = dict(pr=2229, head=HEAD_A)
    rows = [
        row(reviewer, 2, "decision", "changes_requested", author_task, payload=head),
        row(reviewer, 3, "test", "passed", author_task, payload=head),
        row(reviewer, 4, "done", "done", "review/first"),
        row(reviewer, 32, "decision", "changes_requested", author_task, payload=head),
        row(reviewer, 33, "test", "passed", "different/task", payload=head),
        row(reviewer, 34, "done", "done", "review/first"),
        row(reviewer, 42, "decision", "rco_pass", author_task, payload=head),
        row(reviewer, 43, "test", "passed", author_task, payload=dict(pr=2229, head=HEAD_B)),
        row(reviewer, 44, "test", "passed", author_task, payload=dict(pr=2230, head=HEAD_A)),
        row(reviewer, 46, "done", "done", "review/second"),
        row(peer, 46, "test", "passed", author_task, payload=head),
        row(peer, 47, "done", "done", "review/first"),
    ]

    lanes, _ = log_lines(shell, rows)
    # The three retries at 12:32-34 leave their five-minute bucket empty.
    assert lanes["RCO1"]["text"].split("|")[0].split() == ["RCO1", "*.......*:.."]
    assert "| 2 verdict 3 test 2 done 1h, 7 since 12:02Z |" in lanes["RCO1"]["text"]
    assert "| 1 test 1 done 1h, 2 since 12:02Z |" in lanes["RCO2"]["text"]


def test_unverified_merge_cannot_consume_key_and_multiple_reporters_count_once(shell):
    author_task = "fable-5/feature"
    rows = []
    for pr in (2229, 2230):
        rows.append(row("claude-rco-1", 1, "decision", "rco_pass", author_task,
                        payload=dict(pr=pr, head=HEAD_A)))
    for minute, reporter, pr, identity in (
        (2, "codex-lead-1", 2229, "spoof"),
        (3, "codex-tools-1", 2229, None),
        (4, "codex-lead-1", 2229, None),
        (5, "codex-lead-1", 2230, None),
    ):
        rows.append(row(reporter, minute, task=author_task, uuid=identity,
                        payload=dict(pr=pr, merge_commit=HEAD_B)))

    before_verified, _ = log_lines(shell, rows[:3])
    assert "review rounds 2, merged 0" in before_verified["FABLE"]["text"]
    lanes, _ = log_lines(shell, rows)
    assert "review rounds 2, merged 2" in lanes["FABLE"]["text"]


def test_hour_and_day_cutoffs_exclude_boundary_and_future_outcomes(shell):
    timestamps = [
        "2026-12-01T13:00:00Z",  # Exactly one day ago.
        "2026-12-01T13:00:01Z",
        "2026-12-02T12:00:00Z",  # Exactly one hour ago.
        "2026-12-02T12:00:01Z",
        "2026-12-02T12:55:00Z",  # Exactly five minutes ago.
        "2026-12-02T12:55:01Z",
        "2026-12-02T13:00:01Z",
    ]
    rows = [row("codex-tools-1", -1, "done", "done", f"tools/{i}", ts=ts)
            for i, ts in enumerate(timestamps)]

    lanes, _ = log_lines(shell, rows, now="2026-12-02T13:00:00Z")
    assert lanes["TOOLS"]["text"].split("|")[0].split() == ["TOOLS", ":.........::"]
    # The row dated one second after the render must not remove the outcome of the day before
    # at 13:00:01Z, which the render still counts (RCO1 on PR 2237).
    assert "| 3 done 1h, 5 24h |" in lanes["TOOLS"]["text"]
