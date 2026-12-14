"""SQLiteVerifierStore.stats must parse each unchanged payload once."""

import json
import sqlite3

from waggledance.adapters.persistence._verifier_pass import stored_pass
from waggledance.adapters.persistence.sqlite_verifier_store import (
    SQLiteVerifierStore,
)


def _count_parses(store):
    calls = {"n": 0}

    def scalar(data):
        calls["n"] += 1
        return stored_pass(data)

    store._conn.create_function(
        "verified_pass", 1, scalar, deterministic=True
    )
    return calls


def test_stats_does_not_reparse_without_a_write(tmp_path):
    path = tmp_path / "verifier.db"
    store = SQLiteVerifierStore(str(path))
    calls = _count_parses(store)
    store.save_result({"passed": True})
    store.save_result({"passed": False, "conflict": True})
    store._conn.execute(
        "INSERT INTO verifier_results VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("bad", "", "", "", 1, 0, 0, 0, 0, "{", 1.0),
    )
    store._conn.commit()

    first = store.stats()
    parsed = calls["n"]
    assert store.stats() == first
    assert calls["n"] == parsed
    assert first["total"] == 3
    assert first["passed"] == 1
    assert first["failed"] == 2
    assert first["conflicts"] == 1

    other = sqlite3.connect(str(path))
    other.execute(
        "UPDATE verifier_results SET data=? WHERE result_id!='bad' AND passed=1",
        (json.dumps({"passed": False}),),
    )
    other.commit()
    other.close()
    assert store.stats()["passed"] == 0

    parsed = calls["n"]
    store.save_result({"passed": True, "hallucination": True})
    saved = store.stats()
    assert calls["n"] == parsed
    assert saved["passed"] == 1
    assert saved["hallucinations"] == 1

    store._conn.execute("UPDATE verifier_results SET created_at=0")
    store._conn.commit()
    assert store.delete_old(max_age_days=1) == 4
    assert store.stats()["total"] == 0
    store.close()
