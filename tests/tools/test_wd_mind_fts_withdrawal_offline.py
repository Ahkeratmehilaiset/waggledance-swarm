"""Synthetic withdrawal at the 32-candidate cutoff, including a fresh filtered build."""

import sqlite3
from contextlib import closing

import pytest

from tools import wd_mind_fts_candidates as fts


def test_withdraw_backfills_shared_term_and_matches_filtered_rebuild(tmp_path):
    anchor = dict(source_identity="synthetic", generation="g1",
                  policy_sha256="ab" * 32, boundary_sha256="cd" * 32)
    end = 3400
    removed = "quartzwithdrawn"
    rows = [
        dict(source_offset=i * 100, source_length=40 + i, screened=True,
             text=f"shared {removed} zircon" if i == 16 else f"shared retained{i}")
        for i in range(1, 34)
    ]
    live = tmp_path / "live.idx"
    rebuilt = tmp_path / "filtered.idx"

    def check(path, term, expected):
        offsets = [row["source_offset"] for row in expected]
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            hits = db.execute("SELECT rowid FROM cand WHERE cand MATCH ? ORDER BY rowid", (term,))
            assert [hit[0] for hit in hits] == offsets
        result = fts.query(path, term, log_end=end, **anchor)
        assert result["index_state"] == "READY"
        assert result["candidates"] == [
            {"source_offset": row["source_offset"], "source_length": row["source_length"]}
            for row in expected[:32]
        ]

    fts.build(live, rows=rows, indexed_end_offset=end, **anchor)
    check(live, "shared", rows)
    for term in (removed, "zircon"):
        check(live, term, [rows[15]])

    fts.withdraw(live, policy_sha256=anchor["policy_sha256"], source_offset=1600, log_end=end)
    survivors = rows[:15] + rows[16:]
    # The caller supplies filtered rows. A new build cannot infer prior tombstones.
    fts.build(rebuilt, rows=survivors, indexed_end_offset=end, **anchor)
    for path in (live, rebuilt):
        check(path, "shared", survivors)
        for term in (removed, "zircon"):
            check(path, term, [])
        # This checks the active file only, not physical media or backups.
        assert removed.encode() not in path.read_bytes()


def test_optimization_failure_rolls_back_both_tables(tmp_path, monkeypatch):
    path = tmp_path / "failure.idx"
    anchor = dict(source_identity="synthetic", generation="g1",
                  policy_sha256="ab" * 32, boundary_sha256="cd" * 32)
    rows = [dict(source_offset=10, source_length=40, screened=True, text="survivor")]
    fts.build(path, rows=rows, indexed_end_offset=50, **anchor)

    class Interrupted(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "optimize" in sql.lower():
                raise sqlite3.OperationalError("synthetic interrupt")
            return super().execute(sql, *args, **kwargs)

    connect = sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, factory=Interrupted, **k))
        with pytest.raises(sqlite3.OperationalError, match="synthetic interrupt"):
            fts.withdraw(path, policy_sha256=anchor["policy_sha256"], source_offset=10, log_end=50)
    assert fts.query(path, "survivor", log_end=50, **anchor)["candidates"] == [
        {"source_offset": 10, "source_length": 40}
    ]
