"""Durable per-profile learning receipts for SQLiteCaseStore."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable
from typing import Any


def _check_profile(profile: str) -> None:
    if not isinstance(profile, str) or not profile or profile.strip() != profile:
        raise ValueError("An explicit profile is required")


def _ensure_watermark(conn: sqlite3.Connection) -> None:
    """Install once, under the store lock. Never inherit the global cutoff.

    Existing rows enter a separate legacy state. Only new observations
    enter the automatic learning queue.
    Each save gets a new identity even when time, ID and payload all match.
    Triggers keep that invariant for writers using other connections too.
    """
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_learning_watermark'"
    ).fetchone():
        return

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        # A concurrent initializer may have completed while we waited.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profile_learning_watermark (
                trajectory_id TEXT PRIMARY KEY,
                profile TEXT NOT NULL,
                stored_at REAL NOT NULL,
                version TEXT NOT NULL DEFAULT (hex(randomblob(16))),
                acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (-1, 0, 1))
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_profile_learning_pending
            ON profile_learning_watermark(profile, stored_at, trajectory_id)
            WHERE acknowledged = 0
        """)
        conn.execute("""
            -- -1 = held for explicit legacy review, 0 = pending, 1 = processed.
            INSERT OR IGNORE INTO profile_learning_watermark
                (trajectory_id, profile, stored_at, acknowledged)
            SELECT trajectory_id, profile, created_at, -1 FROM case_trajectories
        """)
        # REPLACE can omit DELETE triggers. Reset explicitly on every insert.
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS profile_learning_insert
            AFTER INSERT ON case_trajectories BEGIN
                INSERT OR REPLACE INTO profile_learning_watermark
                    (trajectory_id, profile, stored_at)
                VALUES (NEW.trajectory_id, NEW.profile, NEW.created_at);
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS profile_learning_update
            AFTER UPDATE ON case_trajectories BEGIN
                DELETE FROM profile_learning_watermark WHERE trajectory_id = OLD.trajectory_id;
                INSERT INTO profile_learning_watermark (trajectory_id, profile, stored_at)
                VALUES (NEW.trajectory_id, NEW.profile, NEW.created_at);
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS profile_learning_delete
            AFTER DELETE ON case_trajectories BEGIN
                DELETE FROM profile_learning_watermark WHERE trajectory_id = OLD.trajectory_id;
            END
        """)


class ProfileLearningMixin:
    """Fetch raw cases and acknowledge only successful, observed versions."""

    _conn: sqlite3.Connection
    _lock: threading.Lock

    def _initialize_learning_receipts(self) -> None:
        """Install before the first save so new cases never enter the legacy inventory."""
        with self._lock:
            _ensure_watermark(self._conn)

    def legacy_count_profile(self, profile: str) -> int:
        """Count held observations without forwarding them for training."""
        _check_profile(profile)
        with self._lock:
            return self._conn.execute("""
                SELECT COUNT(*) FROM profile_learning_watermark
                WHERE profile = ? AND acknowledged = -1
            """, (profile,)).fetchone()[0]

    def fetch_pending_profile(self, profile: str, limit: int = 5000) -> list[dict[str, Any]]:
        """Return oldest first. Retain the raw rows for acknowledge_profile."""
        _check_profile(profile)
        if type(limit) is not int or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        with self._lock:
            _ensure_watermark(self._conn)
            rows = self._conn.execute("""
                SELECT c.data, w.trajectory_id, w.stored_at, w.version
                FROM profile_learning_watermark AS w
                JOIN case_trajectories AS c ON c.trajectory_id = w.trajectory_id
                WHERE w.profile = ? AND w.acknowledged = 0 AND c.profile = w.profile
                ORDER BY w.stored_at, w.trajectory_id LIMIT ?
            """, (profile, limit)).fetchall()

        result = []
        for data, tid, stored_at, version in rows:
            case = json.loads(data)
            if (not isinstance(case, dict) or case.get("profile") != profile
                    or case.get("trajectory_id") != tid):
                raise ValueError("Stored case identity does not match the profile index")
            case["_stored_at"] = stored_at
            case["_learning_version"] = version
            result.append(case)
        return result

    def acknowledge_profile(self, profile: str, rows: Iterable[dict[str, Any]]) -> int:
        """Return the number newly acknowledged. Stale and duplicate rows are harmless."""
        _check_profile(profile)
        observations = [
            (profile, row["trajectory_id"], row["_stored_at"], row["_learning_version"])
            for row in rows
            if isinstance(row, dict) and row.get("profile") == profile
            and isinstance(row.get("trajectory_id"), str)
            and type(row.get("_stored_at")) in (float, int)
            and isinstance(row.get("_learning_version"), str)
        ]
        if not observations:
            return 0
        with self._lock:
            _ensure_watermark(self._conn)
            with self._conn:
                return self._conn.executemany("""
                    UPDATE profile_learning_watermark SET acknowledged = 1
                    WHERE profile = ? AND trajectory_id = ? AND stored_at = ?
                      AND version = ? AND acknowledged = 0
                """, observations).rowcount

    def pending_count_profile(self, profile: str) -> int:
        """Count pending versions for one explicit profile, including tied saves."""
        _check_profile(profile)
        with self._lock:
            _ensure_watermark(self._conn)
            return self._conn.execute("""
                SELECT COUNT(*) FROM profile_learning_watermark
                WHERE profile = ? AND acknowledged = 0
            """, (profile,)).fetchone()[0]
