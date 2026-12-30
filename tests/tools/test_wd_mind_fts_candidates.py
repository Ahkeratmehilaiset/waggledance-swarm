"""Synthetic regressions for the offset candidate index."""

import hashlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools import wd_mind_fts_candidates as fts


POLICY = "ab" * 32
BOUNDARY = "cd" * 32


def rows():
    return [
        {"source_offset": 10, "source_length": 4, "text": "synthetic alpha token", "screened": True},
        {"source_offset": 20, "source_length": 4, "text": "synthetic beta token", "screened": True},
    ]


def build(path):
    fts.build(
        path,
        source_identity="synthetic-log",
        generation="g1",
        indexed_end_offset=30,
        policy_sha256=POLICY,
        rows=rows(),
        boundary_sha256=BOUNDARY,
    )


def ask(path, text, **overrides):
    fields = {
        "source_identity": "synthetic-log",
        "generation": "g1",
        "policy_sha256": POLICY,
        "log_end": 30,
        "boundary_sha256": BOUNDARY,
    }
    fields.update(overrides)
    return fts.query(path, text, **fields)


def match_rowids(path, text):
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT rowid FROM cand WHERE cand MATCH ? ORDER BY rowid",
                (text,),
            )
        ]
    finally:
        conn.close()


class Candidates(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fts-cand-")
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_build_rejects_spans_past_verified_prefix_before_publication(self):
        path = self.dir / "outside.idx"
        for offset, length in ((29, 2), (30, 1), (2**65, 1)):
            with self.subTest(offset=offset), self.assertRaisesRegex(fts.Refused, "offset"):
                fts.build(path, source_identity="synthetic-log", generation="g1",
                          indexed_end_offset=30, policy_sha256=POLICY, boundary_sha256=BOUNDARY,
                          rows=[dict(rows()[0], source_offset=offset, source_length=length)])
            self.assertFalse(path.exists())

    def test_invalid_span_refuses_the_whole_candidate_list(self):
        from contextlib import closing
        path = self.dir / "invalid-span.idx"
        build(path)
        for length in (10, 11, 0, -1, 1.5, "invalid"):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE spans SET source_length=? WHERE source_offset=20", (length,))
            got = ask(path, "synthetic")
            if length == 10:
                self.assertEqual(got["index_state"], "READY")
                self.assertEqual(len(got["candidates"]), 2)
            else:
                self.assertEqual(got["index_state"], "REBUILD_REQUIRED")
                self.assertEqual(got["candidates"], [])

    def test_query_returns_offset_and_length_only(self):
        path = self.dir / "ready.idx"
        build(path)
        got = ask(path, "alpha")
        self.assertEqual(got["schema"], "wd.mind-candidate-offsets.v1")
        self.assertEqual(got["authority"], "none")
        self.assertEqual(got["index_state"], "READY")
        self.assertEqual(got["candidates"], [{"source_offset": 10, "source_length": 4}])
        self.assertEqual(set(got["candidates"][0]), {"source_offset", "source_length"})
        self.assertNotIn("rank_score", got)
        self.assertNotIn("erased", got)
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            names = [
                item[0]
                for item in conn.execute("SELECT name FROM sqlite_master WHERE name = 'messages'")
            ]
            body = conn.execute("SELECT body FROM cand WHERE rowid = 10").fetchone()
        finally:
            conn.close()
        self.assertEqual(names, [])
        self.assertEqual(body, (None,))

    def test_withdraw_matches_directly_and_does_not_claim_erasure(self):
        path = self.dir / "withdraw.idx"
        build(path)
        fts.withdraw(path, policy_sha256=POLICY, source_offset=10, log_end=30)
        self.assertEqual(match_rowids(path, "alpha"), [])
        self.assertEqual(match_rowids(path, "beta"), [20])
        got = ask(path, "alpha")
        self.assertEqual(got["index_state"], "READY")
        self.assertEqual(got["candidates"], [])
        self.assertNotIn("erased", got)
        kept = ask(path, "beta")
        self.assertEqual(kept["candidates"], [{"source_offset": 20, "source_length": 4}])
        source = Path(fts.__file__).read_text(encoding="utf-8")
        self.assertNotIn("VALUES ('delete'", source)
        self.assertNotIn('VALUES ("delete"', source)

    def test_span_delete_without_fts_delete_is_not_hidden(self):
        path = self.dir / "mask.idx"
        build(path)
        conn = sqlite3.connect(path)
        conn.execute("DELETE FROM spans WHERE source_offset = 10")
        conn.commit()
        conn.close()
        self.assertEqual(match_rowids(path, "alpha"), [10])
        got = ask(path, "alpha")
        self.assertEqual(got["index_state"], "REBUILD_REQUIRED")
        self.assertEqual(got["candidates"], [])

    def test_boundary_is_required_and_fail_closed(self):
        path = self.dir / "boundary.idx"
        build(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        with self.assertRaises(fts.Refused) as missing:
            ask(path, "alpha", boundary_sha256=None)
        self.assertEqual(missing.exception.reason, "unknown")
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        wrong = ask(path, "alpha", boundary_sha256="ef" * 32)
        self.assertEqual(wrong["index_state"], "REBUILD_REQUIRED")
        self.assertEqual(wrong["candidates"], [])
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)

    def test_stale_tail_and_second_build_keep_the_file(self):
        path = self.dir / "stale.idx"
        build(path)
        before = path.read_bytes()
        tail = ask(path, "alpha", log_end=31)
        self.assertEqual(tail["index_state"], "STALE_TAIL")
        self.assertEqual(tail["candidates"], [])
        with self.assertRaises(fts.Refused) as rebuild:
            build(path)
        self.assertEqual(rebuild.exception.reason, "rebuild")
        self.assertEqual(path.read_bytes(), before)

    def test_query_does_not_create_a_file_or_change_bytes(self):
        missing = self.dir / "missing.idx"
        got = ask(missing, "alpha")
        self.assertEqual(got["index_state"], "REBUILD_REQUIRED")
        self.assertEqual(got["candidates"], [])
        self.assertFalse(missing.exists())
        for suffix in ("-journal", "-wal", "-shm"):
            self.assertFalse(Path(str(missing) + suffix).exists())
        path = self.dir / "stable.idx"
        build(path)
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        ready = ask(path, "alpha")
        self.assertEqual(ready["index_state"], "READY")
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)
        self.assertFalse(Path(str(path) + "-wal").exists())

    def test_foreign_files_are_not_deleted(self):
        foreign = self.dir / "foreign.idx"
        foreign.write_bytes(b"not-our-index")
        with self.assertRaises(fts.Refused) as blocked:
            build(foreign)
        self.assertEqual(blocked.exception.reason, "rebuild")
        self.assertEqual(foreign.read_bytes(), b"not-our-index")
        with self.assertRaises(fts.Refused) as refused:
            fts.purge(foreign)
        self.assertEqual(refused.exception.reason, "ownership")
        self.assertEqual(foreign.read_bytes(), b"not-our-index")
        untouched = ask(foreign, "alpha")
        self.assertEqual(untouched["index_state"], "REBUILD_REQUIRED")
        self.assertEqual(foreign.read_bytes(), b"not-our-index")
        sidecar = Path(str(self.dir / "blocked.idx") + "-wal")
        sidecar.write_bytes(b"foreign-wal")
        with self.assertRaises(fts.Refused) as wal:
            build(self.dir / "blocked.idx")
        self.assertEqual(wal.exception.reason, "rebuild")
        self.assertEqual(sidecar.read_bytes(), b"foreign-wal")
        self.assertFalse((self.dir / "blocked.idx").exists())
        neighbor = self.dir / "neighbor.db"
        neighbor.write_bytes(b"neighbor")
        path = self.dir / "owned.idx"
        build(path)
        fts.purge(path)
        self.assertFalse(path.exists())
        self.assertEqual(neighbor.read_bytes(), b"neighbor")

    def test_refused_withdraw_leaves_the_match(self):
        path = self.dir / "leave.idx"
        build(path)
        with self.assertRaises(fts.Refused) as stale:
            fts.withdraw(path, policy_sha256="11" * 32, source_offset=10, log_end=30)
        self.assertEqual(stale.exception.reason, "stale")
        with self.assertRaises(fts.Refused) as missing:
            fts.withdraw(path, policy_sha256=POLICY, source_offset=99, log_end=30)
        self.assertEqual(missing.exception.reason, "offset")
        self.assertEqual(match_rowids(path, "alpha"), [10])
        self.assertEqual(ask(path, "alpha")["candidates"], [{"source_offset": 10, "source_length": 4}])

    def test_unscreened_and_missing_policy_create_nothing(self):
        path = self.dir / "refuse.idx"
        with self.assertRaises(fts.Refused) as missing:
            fts.build(
                path,
                source_identity="synthetic-log",
                generation="g1",
                indexed_end_offset=30,
                policy_sha256="",
                rows=rows(),
                boundary_sha256=BOUNDARY,
            )
        self.assertEqual(missing.exception.reason, "unknown")
        self.assertFalse(path.exists())
        with self.assertRaises(fts.Refused) as no_boundary:
            fts.build(
                path,
                source_identity="synthetic-log",
                generation="g1",
                indexed_end_offset=30,
                policy_sha256=POLICY,
                rows=rows(),
            )
        self.assertEqual(no_boundary.exception.reason, "unknown")
        self.assertFalse(path.exists())
        with self.assertRaises(fts.Refused) as caught:
            fts.build(
                path,
                source_identity="synthetic-log",
                generation="g1",
                indexed_end_offset=30,
                policy_sha256=POLICY,
                boundary_sha256=BOUNDARY,
                rows=[{"source_offset": 1, "source_length": 2, "text": "no", "screened": False}],
            )
        self.assertEqual(caught.exception.reason, "unscreened")
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=1)
