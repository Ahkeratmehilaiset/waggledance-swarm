"""Profile-isolated SQLite store for night-learned procedures.

Each of HOME, FACTORY, COTTAGE, GADGET, VALIDATION and DEFAULT has its own rows.
A chain with both positive and negative evidence is hidden, whichever
arrived first. Each distinct observation is applied once, so a retry after a
failed acknowledgement does not count twice. Writes are single-row
transactions, so two open stores cannot erase each other.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

PROFILES = ("HOME", "FACTORY", "COTTAGE", "GADGET", "VALIDATION", "DEFAULT")
_HEADER = b"SQLite format 3\x00"


class ProfileProceduralError(ValueError):
    """The store refused a write or a cold read."""


@dataclass
class ProfileProcedure:
    profile: str
    goal_type: str
    capability_chain: tuple[str, ...]
    success_count: int = 0
    fail_count: int = 0
    inserted: bool = False

    @property
    def conflicted(self) -> bool:
        return self.success_count > 0 and self.fail_count > 0

    def to_dict(self) -> dict:
        return {
            "profile": self.profile,
            "goal_type": self.goal_type,
            "capability_chain": list(self.capability_chain),
            "success_count": self.success_count,
            "fail_count": self.fail_count,
        }


class ProfileProceduralStore:
    """SQLite procedure memory keyed by profile, chain and trajectory.

    Constructor: ``ProfileProceduralStore(persist_path)``.
    ``persist_path`` is the private database file. A missing file is
    created. An existing non-database file is refused and left unchanged.
    """

    def __init__(self, persist_path: str):
        if not isinstance(persist_path, str) or not persist_path.strip():
            raise ProfileProceduralError("persist_path is required")
        self._path = Path(persist_path)
        if self._path.exists():
            if not self._path.is_file():
                raise ProfileProceduralError(
                    f"persistence path is not a file: {self._path}"
                )
            with self._path.open("rb") as stream:
                header = stream.read(16)
            if not header.startswith(_HEADER):
                raise ProfileProceduralError(
                    f"unreadable persistence file: {self._path}"
                )
        else:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def observe(
        self,
        *,
        profile: str,
        goal_type: str,
        capability_chain: tuple[str, ...] | list[str],
        trajectory_id: str,
        positive: bool,
    ) -> ProfileProcedure:
        """Deduplicate retries while retaining contradictory observations."""
        if type(positive) is not bool:
            raise ProfileProceduralError("positive must be a boolean")
        chain = _validated_chain(capability_chain)
        goal = _validated_token(goal_type, "goal_type")
        prof = _validated_profile(profile)
        tid = _validated_token(trajectory_id, "trajectory_id")
        chain_text = json.dumps(list(chain), separators=(",", ":"))
        with self._transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO evidence (
                    trajectory_id, profile, goal_type, capability_chain, positive
                ) VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
                """,
                (tid, prof, goal, chain_text, 1 if positive else 0),
            )
            inserted = cursor.rowcount == 1
            success, fail = _counts(conn, prof, goal, chain_text)
        return ProfileProcedure(
            profile=prof,
            goal_type=goal,
            capability_chain=chain,
            success_count=success,
            fail_count=fail,
            inserted=inserted,
        )

    def visible_procedures(self, profile: str) -> list[dict]:
        """Cold-readable procedures for one profile, conflicts excluded."""
        prof = _validated_profile(profile)
        with self._transaction(write=False) as conn:
            rows = conn.execute(
                """
                SELECT goal_type, capability_chain,
                       SUM(positive) AS success_count,
                       SUM(1 - positive) AS fail_count
                FROM evidence
                WHERE profile = ?
                GROUP BY goal_type, capability_chain
                HAVING NOT (success_count > 0 AND fail_count > 0)
                ORDER BY goal_type, capability_chain
                """,
                (prof,),
            ).fetchall()
        return [
            {
                "profile": prof,
                "goal_type": goal_type,
                "capability_chain": json.loads(chain_text),
                "success_count": int(success_count),
                "fail_count": int(fail_count),
            }
            for goal_type, chain_text, success_count, fail_count in rows
        ]

    def _ensure_schema(self) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS evidence (
                    trajectory_id TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    goal_type TEXT NOT NULL,
                    capability_chain TEXT NOT NULL,
                    positive INTEGER NOT NULL CHECK (positive IN (0, 1)),
                    PRIMARY KEY (profile, goal_type, capability_chain, trajectory_id, positive)
                )
                """
            )

    @contextmanager
    def _transaction(self, *, write: bool = True):
        conn = sqlite3.connect(str(self._path), timeout=5, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def _counts(conn: sqlite3.Connection, profile: str, goal: str, chain_text: str):
    success, fail = conn.execute(
        """
        SELECT COALESCE(SUM(positive), 0), COALESCE(SUM(1 - positive), 0)
        FROM evidence
        WHERE profile = ? AND goal_type = ? AND capability_chain = ?
        """,
        (profile, goal, chain_text),
    ).fetchone()
    return int(success), int(fail)


def _validated_profile(profile: str) -> str:
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ProfileProceduralError(f"profile is not isolated: {profile!r}")
    return profile


def _validated_token(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ProfileProceduralError(f"{label} is empty or malformed")
    return value


def _validated_chain(chain: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    if not isinstance(chain, (tuple, list)) or not chain:
        raise ProfileProceduralError("capability chain is empty")
    return tuple(_validated_token(item, "capability_id") for item in chain)
