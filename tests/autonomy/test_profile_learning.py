
"""Profile learning against the real SQLite schema, including legacy writers."""

import sqlite3
from unittest.mock import patch

import pytest

from waggledance.adapters.persistence.sqlite_case_store import SQLiteCaseStore


@pytest.fixture
def store(tmp_path):
    db = SQLiteCaseStore(str(tmp_path / "cases.db"))
    try:
        yield db
    finally:
        db.close()


def save(db, tid, profile="HOME", **extra):
    db.save_case({"trajectory_id": tid, "profile": profile, **extra})


def test_legacy_rows_and_global_watermark_are_independent(store):
    profiles = ("HOME", "FACTORY", "COTTAGE", "GADGET", "DEFAULT")
    with patch("time.time", return_value=10.0):
        for profile in profiles:
            save(store, profile, profile, goal={"type": "observe"})
        save(store, "unscoped", "")
        store.set_watermark(20.0)

    assert store.pending_count() == 0
    for profile in profiles:
        assert store.pending_count_profile(profile) == 1
        rows = store.fetch_pending_profile(profile)
        assert [r["trajectory_id"] for r in rows] == [profile]
        assert rows[0]["goal"] == {"type": "observe"}
        assert rows[0]["_stored_at"] == 10.0
        other = "FACTORY" if profile == "HOME" else "HOME"
        assert store.acknowledge_profile(other, rows) == 0
        assert store.acknowledge_profile(profile, rows) == 1
        assert store.pending_count_profile(profile) == 0
    assert store.get_watermark() == 20.0


def test_partial_ack_ties_and_backdated_arrival(store):
    with patch("time.time", return_value=10.0):
        for tid in "cba":
            save(store, tid)
        page = store.fetch_pending_profile("HOME", limit=2)
        assert [r["trajectory_id"] for r in page] == ["a", "b"]
        save(store, "d")
        assert store.acknowledge_profile("HOME", page[1:] * 2) == 1
        assert store.acknowledge_profile("HOME", page[1:]) == 0
    with patch("time.time", return_value=1.0):
        save(store, "late")
    assert store.pending_count_profile("HOME") == 4
    assert [r["trajectory_id"] for r in store.fetch_pending_profile("HOME")] == [
        "late", "a", "c", "d"
    ]


def test_exact_version_even_after_identical_resave_and_restart(tmp_path):
    path = str(tmp_path / "cases.db")
    first = SQLiteCaseStore(path)
    writer = SQLiteCaseStore(path)
    try:
        with patch("time.time", return_value=7.0):
            save(first, "one")
            old = first.fetch_pending_profile("HOME")
            save(writer, "one")
            assert first.acknowledge_profile("HOME", old) == 0
            fresh = first.fetch_pending_profile("HOME")
            assert first.acknowledge_profile("HOME", fresh) == 1
            save(writer, "two")
    finally:
        writer.close()
        first.close()

    reopened = SQLiteCaseStore(path)
    try:
        assert [r["trajectory_id"] for r in reopened.fetch_pending_profile("HOME")] == ["two"]
        with patch("time.time", return_value=7.0):
            save(reopened, "one", value=2)
        assert reopened.acknowledge_profile("HOME", fresh) == 0
        assert reopened.pending_count_profile("HOME") == 2
    finally:
        reopened.close()


def test_profile_move_and_delete_do_not_leave_pending_rows(store):
    save(store, "case")
    old = store.fetch_pending_profile("HOME")
    save(store, "case", "FACTORY")
    assert store.acknowledge_profile("HOME", old) == 0
    assert store.pending_count_profile("HOME") == 0
    assert store.pending_count_profile("FACTORY") == 1
    assert store.delete_old(max_age_days=-1) == 1
    assert store.pending_count_profile("FACTORY") == 0


def test_missing_or_changed_observation_cannot_advance(store):
    save(store, "a")
    save(store, "b")
    row = store.fetch_pending_profile("HOME", limit=1)[0]
    assert store.acknowledge_profile("HOME", [
        store.get_case("a"), dict(row, trajectory_id="b"), dict(row, _stored_at=-1),
        dict(row, profile="FACTORY"), {},
    ]) == 0
    assert store.pending_count_profile("HOME") == 2


@pytest.mark.parametrize("profile", [None, "", " ", " HOME "])
def test_unscoped_requests_fail_closed(store, profile):
    with pytest.raises(ValueError):
        store.fetch_pending_profile(profile)
    with pytest.raises(ValueError):
        store.pending_count_profile(profile)
    with pytest.raises(ValueError):
        store.acknowledge_profile(profile, [])


def test_corrupt_profile_binding_is_not_returned(store):
    save(store, "a")
    with store._conn:
        store._conn.execute("UPDATE case_trajectories SET profile = 'FACTORY'")
    with pytest.raises(ValueError):
        store.fetch_pending_profile("FACTORY")


def test_in_place_update_reopens_only_the_changed_case(store):
    save(store, "a")
    save(store, "b")
    rows = store.fetch_pending_profile("HOME")
    assert store.acknowledge_profile("HOME", rows) == 2
    with store._conn:
        store._conn.execute("UPDATE case_trajectories SET intent = 'new' WHERE trajectory_id = 'b'")
    assert store.acknowledge_profile("HOME", rows) == 0
    assert [r["trajectory_id"] for r in store.fetch_pending_profile("HOME")] == ["b"]


def test_acknowledgement_rolls_back_whole_batch_on_error(store):
    with patch("time.time", return_value=3.0):
        save(store, "a")
        save(store, "b")
    rows = store.fetch_pending_profile("HOME")
    store._conn.execute("""
        CREATE TEMP TRIGGER fail_second BEFORE UPDATE ON profile_learning_watermark
        WHEN NEW.trajectory_id = 'b' BEGIN SELECT RAISE(ABORT, 'test failure'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="test failure"):
        store.acknowledge_profile("HOME", rows)
    assert store.fetch_pending_profile("HOME") == rows
    store._conn.execute("DROP TRIGGER fail_second")
    assert store.acknowledge_profile("HOME", rows) == 2


def test_zero_limit_and_invalid_limit(store):
    save(store, "a")
    assert store.fetch_pending_profile("HOME", 0) == []
    with pytest.raises(ValueError):
        store.fetch_pending_profile("HOME", -1)
    assert store.pending_count_profile("HOME") == 1


def test_upgrade_holds_existing_cases_without_replay(tmp_path):
    path = str(tmp_path / "existing.db")
    # Simulate the original schema, before profile receipts were installed.
    old = SQLiteCaseStore(path)
    old.close()
    with sqlite3.connect(path) as conn:
        for event in ("insert", "update", "delete"):
            conn.execute(f"DROP TRIGGER IF EXISTS profile_learning_{event}")
        conn.execute("DROP TABLE IF EXISTS profile_learning_watermark")
        payload = ('{"trajectory_id":"legacy","profile":"HOME","quality_grade":"gold",'
                   '"selected_capabilities":[{"capability_id":"solve.symbolic"}],'
                   '"verifier_result":{"passed":true}}')
        conn.execute(
            "INSERT INTO case_trajectories (trajectory_id, profile, data, created_at) "
            "VALUES ('legacy', 'HOME', ?, 1)", (payload,))
    conn.close()

    for _ in range(2):
        db = SQLiteCaseStore(path)
        try:
            assert db.fetch_pending_profile("HOME") == []
            assert db.legacy_count_profile("HOME") == 1
            assert db.legacy_count_profile("FACTORY") == 0
            assert db._conn.execute("SELECT data FROM case_trajectories").fetchone()[0] == payload
        finally:
            db.close()

    db = SQLiteCaseStore(path)
    try:
        save(db, "fresh")
        assert [r["trajectory_id"] for r in db.fetch_pending_profile("HOME")] == ["fresh"]
        assert db.legacy_count_profile("HOME") == 1
    finally:
        db.close()
