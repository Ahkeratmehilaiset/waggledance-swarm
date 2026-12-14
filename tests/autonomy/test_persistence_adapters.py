"""
Tests for persistence adapters: SQLiteWorldStore, SQLiteProceduralStore,
SQLiteWorkingMemory, SQLiteCaseStore, SQLiteVerifierStore, and runtime wiring.

All tests use in-memory SQLite databases or tmp_path isolation.
"""

import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from waggledance.adapters.persistence.sqlite_world_store import SQLiteWorldStore
from waggledance.adapters.persistence.sqlite_procedural_store import SQLiteProceduralStore
from waggledance.adapters.persistence.sqlite_working_memory import SQLiteWorkingMemory
from waggledance.adapters.persistence.sqlite_case_store import SQLiteCaseStore
from waggledance.adapters.persistence.sqlite_verifier_store import SQLiteVerifierStore


class TestSQLiteWorldStore:
    def setup_method(self):
        self.store = SQLiteWorldStore(db_path=":memory:")

    def teardown_method(self):
        self.store.close()

    def test_upsert_and_get_baseline(self):
        self.store.upsert_baseline("hive.1", "temperature", 35.0, confidence=0.9)
        result = self.store.get_baseline("hive.1", "temperature")
        assert result is not None
        assert result["baseline_value"] == pytest.approx(35.0)
        assert result["confidence"] == pytest.approx(0.9)

    def test_get_nonexistent_baseline(self):
        result = self.store.get_baseline("nope", "nope")
        assert result is None

    def test_get_entity_baselines(self):
        self.store.upsert_baseline("hive.1", "temp", 35.0)
        self.store.upsert_baseline("hive.1", "weight", 33.0)
        self.store.upsert_baseline("hive.2", "temp", 34.0)
        baselines = self.store.get_entity_baselines("hive.1")
        assert len(baselines) == 2

    def test_upsert_entity(self):
        self.store.upsert_entity("hive.1", "sensor", {"type": "temp"}, "cottage")
        # Should not raise on update
        self.store.upsert_entity("hive.1", "sensor", {"type": "temp", "unit": "C"}, "cottage")

    def test_save_and_list_snapshots(self):
        self.store.save_snapshot("snap-1", {"entities": {}}, profile="cottage")
        self.store.save_snapshot("snap-2", {"entities": {}}, profile="cottage")
        snapshots = self.store.list_snapshots(profile="cottage", limit=10)
        assert len(snapshots) == 2


class TestSQLiteProceduralStore:
    def setup_method(self):
        self.store = SQLiteProceduralStore(db_path=":memory:")

    def teardown_method(self):
        self.store.close()

    def test_store_procedure(self):
        self.store.store_procedure(
            procedure_id="p1",
            intent="SOLVE",
            capability_chain=["solve.math", "verify.hallucination"],
            quality_grade="gold",
            source_case_id="case-1",
        )
        proc = self.store.get_procedure("SOLVE")
        assert proc is not None
        assert proc["quality_grade"] == "gold"

    def test_get_nonexistent_procedure(self):
        assert self.store.get_procedure("NONEXISTENT") is None

    def test_store_anti_pattern(self):
        self.store.store_anti_pattern(
            pattern_id="ap1",
            intent="SOLVE",
            capability_chain=["bad.cap"],
            failure_reason="verifier_failed",
        )
        assert self.store.is_anti_pattern("SOLVE", ["bad.cap"]) is True
        assert self.store.is_anti_pattern("SOLVE", ["good.cap"]) is False

    def test_list_procedures(self):
        self.store.store_procedure("p1", "SOLVE", ["a"], "gold")
        self.store.store_procedure("p2", "OBSERVE", ["b"], "silver")
        procs = self.store.list_procedures()
        assert len(procs) >= 2

    def test_stats(self):
        self.store.store_procedure("p1", "SOLVE", ["a"], "gold")
        self.store.store_anti_pattern("ap1", "SOLVE", ["b"], "failed")
        stats = self.store.stats()
        assert stats["procedures"] >= 1
        assert stats["anti_patterns"] >= 1


class TestSQLiteWorkingMemory:
    def setup_method(self):
        self.mem = SQLiteWorkingMemory(db_path=":memory:")

    def teardown_method(self):
        self.mem.close()

    def test_store_and_get(self):
        self.mem.store("key1", {"data": "value"}, category="context")
        result = self.mem.get("key1")
        assert result is not None

    def test_get_nonexistent(self):
        assert self.mem.get("nope") is None

    def test_get_by_category(self):
        self.mem.store("k1", "v1", category="a")
        self.mem.store("k2", "v2", category="a")
        self.mem.store("k3", "v3", category="b")
        items = self.mem.get_by_category("a")
        assert len(items) == 2

    def test_clear_category(self):
        self.mem.store("k1", "v1", category="temp")
        self.mem.store("k2", "v2", category="temp")
        self.mem.store("k3", "v3", category="perm")
        self.mem.clear_category("temp")
        assert self.mem.get("k1") is None
        assert self.mem.get("k3") is not None

    def test_expiration(self):
        self.mem.store("k1", "v1", category="temp", ttl_seconds=-1)
        self.mem.clear_expired()
        assert self.mem.get("k1") is None

    def test_clear_session(self):
        self.mem.store("k1", "v1", category="ctx", session_id="s1")
        self.mem.store("k2", "v2", category="ctx", session_id="s2")
        self.mem.clear_session("s1")
        assert self.mem.get("k1") is None
        assert self.mem.get("k2") is not None

    def test_stats(self):
        self.mem.store("k1", "v1")
        stats = self.mem.stats()
        assert isinstance(stats, dict)


# ── SQLiteCaseStore ──────────────────────────────────────

class TestSQLiteCaseStore:
    def setup_method(self):
        self.store = SQLiteCaseStore(db_path=":memory:")

    def teardown_method(self):
        self.store.close()

    def _make_case(self, tid="traj-001", grade="gold", intent="solve",
                   profile="cottage", passed=True):
        return {
            "trajectory_id": tid,
            "goal": {"type": "SOLVE", "description": "test"},
            "quality_grade": grade,
            "profile": profile,
            "selected_capabilities": [
                {"capability_id": "solve.math"},
            ],
            "verifier_result": {"passed": passed, "confidence": 0.95},
            "world_snapshot_before": {"snapshot_id": "snap-before"},
            "world_snapshot_after": {"snapshot_id": "snap-after"},
        }

    def test_save_and_get(self):
        case = self._make_case()
        tid = self.store.save_case(case, intent="solve")
        assert tid == "traj-001"
        result = self.store.get_case("traj-001")
        assert result is not None
        assert result["quality_grade"] == "gold"
        assert "_stored_at" in result

    def test_get_nonexistent(self):
        assert self.store.get_case("nonexistent") is None

    def test_save_replaces(self):
        self.store.save_case(self._make_case(grade="bronze"), intent="solve")
        self.store.save_case(self._make_case(grade="gold"), intent="solve")
        result = self.store.get_case("traj-001")
        assert result["quality_grade"] == "gold"

    def test_list_cases(self):
        self.store.save_case(self._make_case("t1", "gold"), intent="solve")
        self.store.save_case(self._make_case("t2", "silver"), intent="observe")
        self.store.save_case(self._make_case("t3", "bronze"), intent="solve")
        cases = self.store.list_cases()
        assert len(cases) == 3

    def test_list_cases_filter_grade(self):
        self.store.save_case(self._make_case("t1", "gold"))
        self.store.save_case(self._make_case("t2", "silver"))
        gold = self.store.list_cases(quality_grade="gold")
        assert len(gold) == 1
        assert gold[0]["trajectory_id"] == "t1"

    def test_list_cases_filter_intent(self):
        self.store.save_case(self._make_case("t1"), intent="solve")
        self.store.save_case(self._make_case("t2"), intent="observe")
        solve = self.store.list_cases(intent="solve")
        assert len(solve) == 1

    def test_list_cases_filter_profile(self):
        self.store.save_case(self._make_case("t1", profile="cottage"))
        self.store.save_case(self._make_case("t2", profile="field"))
        cottage = self.store.list_cases(profile="cottage")
        assert len(cottage) == 1

    def test_list_cases_filter_since(self):
        self.store.save_case(self._make_case("t1"))
        future = time.time() + 3600
        cases = self.store.list_cases(since=future)
        assert len(cases) == 0

    def test_list_cases_limit(self):
        for i in range(10):
            self.store.save_case(self._make_case(f"t{i}"))
        limited = self.store.list_cases(limit=3)
        assert len(limited) == 3

    def test_list_full(self):
        self.store.save_case(self._make_case("t1", "gold"))
        self.store.save_case(self._make_case("t2", "silver"))
        full = self.store.list_full()
        assert len(full) == 2
        assert "trajectory_id" in full[0]

    def test_list_full_filter_grade(self):
        self.store.save_case(self._make_case("t1", "gold"))
        self.store.save_case(self._make_case("t2", "silver"))
        gold = self.store.list_full(quality_grade="gold")
        assert len(gold) == 1

    def test_count(self):
        assert self.store.count() == 0
        self.store.save_case(self._make_case("t1", "gold"))
        self.store.save_case(self._make_case("t2", "silver"))
        assert self.store.count() == 2
        assert self.store.count(quality_grade="gold") == 1

    def test_grade_distribution(self):
        self.store.save_case(self._make_case("t1", "gold"))
        self.store.save_case(self._make_case("t2", "gold"))
        self.store.save_case(self._make_case("t3", "silver"))
        dist = self.store.grade_distribution()
        assert dist["gold"] == 2
        assert dist["silver"] == 1

    def test_delete_old(self):
        self.store.save_case(self._make_case("t1"))
        # Force an old record by manipulating created_at
        self.store._conn.execute(
            "UPDATE case_trajectories SET created_at = ? WHERE trajectory_id = ?",
            (time.time() - 200 * 86400, "t1"))
        self.store._conn.commit()
        deleted = self.store.delete_old(max_age_days=90)
        assert deleted == 1
        assert self.store.count() == 0

    def test_stats(self):
        self.store.save_case(self._make_case("t1", "gold"))
        self.store.save_case(self._make_case("t2", "silver"))
        stats = self.store.stats()
        assert stats["total"] == 2
        assert "grades" in stats
        assert stats["gold_rate"] == pytest.approx(0.5)

    def test_capability_chain_indexed(self):
        case = self._make_case()
        case["selected_capabilities"] = [
            {"capability_id": "solve.math"},
            {"capability_id": "verify.hallucination"},
        ]
        self.store.save_case(case)
        cases = self.store.list_cases()
        assert cases[0]["capability_chain"] == ["solve.math", "verify.hallucination"]

    def test_verifier_fields_indexed(self):
        case = self._make_case(passed=True)
        case["verifier_result"]["confidence"] = 0.85
        self.store.save_case(case)
        cases = self.store.list_cases()
        assert cases[0]["verifier_passed"] is True
        assert cases[0]["verifier_confidence"] == pytest.approx(0.85)


# ── SQLiteVerifierStore ──────────────────────────────────

class TestSQLiteVerifierStore:
    def setup_method(self):
        self.store = SQLiteVerifierStore(db_path=":memory:")

    def teardown_method(self):
        self.store.close()

    def _make_result(self, passed=True, confidence=0.9, conflict=False,
                     hallucination=False):
        return {
            "passed": passed,
            "confidence": confidence,
            "residual_improvement": 0.1,
            "conflict": conflict,
            "hallucination": hallucination,
            "checks": ["field_check"],
        }

    def test_save_and_get(self):
        rid = self.store.save_result(
            self._make_result(),
            action_id="act-1",
            capability_id="solve.math")
        assert isinstance(rid, str) and len(rid) == 12
        result = self.store.get_result(rid)
        assert result is not None
        assert result["passed"] is True
        assert result["action_id"] == "act-1"
        assert result["capability_id"] == "solve.math"
        assert "_stored_at" in result

    def test_get_nonexistent(self):
        assert self.store.get_result("nonexistent") is None

    def test_get_by_action(self):
        self.store.save_result(self._make_result(), action_id="act-1")
        result = self.store.get_by_action("act-1")
        assert result is not None
        assert result["action_id"] == "act-1"

    def test_get_by_action_nonexistent(self):
        assert self.store.get_by_action("nope") is None

    def test_get_by_action_returns_latest(self):
        self.store.save_result(
            self._make_result(confidence=0.5), action_id="act-1")
        time.sleep(0.01)
        self.store.save_result(
            self._make_result(confidence=0.9), action_id="act-1")
        result = self.store.get_by_action("act-1")
        assert result["confidence"] == pytest.approx(0.9)

    def test_get_by_trajectory(self):
        self.store.save_result(
            self._make_result(), action_id="a1", trajectory_id="traj-1")
        self.store.save_result(
            self._make_result(), action_id="a2", trajectory_id="traj-1")
        self.store.save_result(
            self._make_result(), action_id="a3", trajectory_id="traj-2")
        results = self.store.get_by_trajectory("traj-1")
        assert len(results) == 2

    def test_list_results(self):
        self.store.save_result(self._make_result(passed=True), action_id="a1")
        self.store.save_result(self._make_result(passed=False), action_id="a2")
        all_results = self.store.list_results()
        assert len(all_results) == 2

    def test_list_results_filter_passed(self):
        self.store.save_result(self._make_result(passed=True), action_id="a1")
        self.store.save_result(self._make_result(passed=False), action_id="a2")
        passed = self.store.list_results(passed=True)
        assert len(passed) == 1
        assert passed[0]["passed"] is True

    def test_list_results_filter_capability(self):
        self.store.save_result(
            self._make_result(), capability_id="solve.math")
        self.store.save_result(
            self._make_result(), capability_id="detect.anomaly")
        math = self.store.list_results(capability_id="solve.math")
        assert len(math) == 1

    def test_list_results_filter_since(self):
        self.store.save_result(self._make_result())
        future = time.time() + 3600
        results = self.store.list_results(since=future)
        assert len(results) == 0

    def test_list_results_limit(self):
        for i in range(10):
            self.store.save_result(self._make_result(), action_id=f"a{i}")
        limited = self.store.list_results(limit=3)
        assert len(limited) == 3

    def test_pass_rate(self):
        self.store.save_result(self._make_result(passed=True))
        self.store.save_result(self._make_result(passed=True))
        self.store.save_result(self._make_result(passed=False))
        rate = self.store.pass_rate()
        assert rate == pytest.approx(2 / 3)

    def test_pass_rate_by_capability(self):
        self.store.save_result(
            self._make_result(passed=True), capability_id="solve.math")
        self.store.save_result(
            self._make_result(passed=False), capability_id="solve.math")
        self.store.save_result(
            self._make_result(passed=True), capability_id="detect.anomaly")
        rate = self.store.pass_rate(capability_id="solve.math")
        assert rate == pytest.approx(0.5)

    def test_pass_rate_empty(self):
        assert self.store.pass_rate() == 0.0

    def test_delete_old(self):
        self.store.save_result(self._make_result())
        # Force old record
        self.store._conn.execute(
            "UPDATE verifier_results SET created_at = ?",
            (time.time() - 200 * 86400,))
        self.store._conn.commit()
        deleted = self.store.delete_old(max_age_days=90)
        assert deleted == 1

    def test_conflict_and_hallucination(self):
        self.store.save_result(
            self._make_result(conflict=True, hallucination=True))
        results = self.store.list_results()
        assert results[0]["conflict"] is True
        assert results[0]["hallucination"] is True

    def test_stats(self):
        self.store.save_result(self._make_result(passed=True))
        self.store.save_result(self._make_result(passed=False, conflict=True))
        self.store.save_result(
            self._make_result(passed=False, hallucination=True))
        stats = self.store.stats()
        assert stats["total"] == 3
        assert stats["passed"] == 1
        assert stats["failed"] == 2
        assert stats["conflicts"] == 1
        assert stats["hallucinations"] == 1
        assert stats["pass_rate"] == pytest.approx(1 / 3)


# ── Runtime wiring ───────────────────────────────────────

class TestPersistenceRuntimeWiring:
    """Tests that AutonomyRuntime correctly wires persistence stores."""

    def test_runtime_initializes_stores(self, tmp_path):
        """Runtime should init all 4 persistence stores when available."""
        db_dir = str(tmp_path / "data")
        with patch("waggledance.adapters.persistence.sqlite_case_store.SQLiteCaseStore.__init__",
                    return_value=None) as mock_case, \
             patch("waggledance.adapters.persistence.sqlite_verifier_store.SQLiteVerifierStore.__init__",
                    return_value=None) as mock_ver:
            from waggledance.core.autonomy.runtime import AutonomyRuntime
            rt = AutonomyRuntime(profile="test")
            assert rt.case_store is not None or rt.world_store is not None

    def test_persist_safe_catches_errors(self):
        """_persist_safe should swallow exceptions."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        def boom():
            raise RuntimeError("kaboom")
        result = rt._persist_safe("test.boom", boom)
        assert result is None

    def test_persist_safe_returns_value(self):
        """_persist_safe should return the function's return value."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        result = rt._persist_safe("test.ok", lambda: 42)
        assert result == 42

    def test_magma_safe_catches_errors(self):
        """_magma_safe should swallow MAGMA adapter exceptions."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")

        def boom():
            raise RuntimeError("magma kaboom")

        result = rt._magma_safe("test.boom", boom)
        assert result is None

    def test_magma_safe_returns_value(self):
        """_magma_safe should return the function's return value."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        result = rt._magma_safe("test.ok", lambda: {"status": "recorded"})
        assert result == {"status": "recorded"}

    def test_stats_includes_persistence(self):
        """Stats should include persistence sections when stores exist."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        stats = rt.stats()
        # If stores were initialised, persistence keys should appear
        if rt.case_store:
            assert "persist_cases" in stats
        if rt.verifier_store:
            assert "persist_verifier" in stats

    def test_stop_closes_stores(self, tmp_path):
        """Stopping the runtime should close persistence stores."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        # Replace stores with mocks that track close()
        mock_store = MagicMock()
        rt.case_store = mock_store
        rt.verifier_store = mock_store
        rt.start()
        rt.stop()
        assert mock_store.close.call_count >= 2

    def test_handle_query_persists_case(self, tmp_path):
        """handle_query should persist the case trajectory."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        mock_case_store = MagicMock()
        rt.case_store = mock_case_store
        result = rt.handle_query("what is 2 + 2?")
        if result.get("executed"):
            mock_case_store.save_case.assert_called()

    def test_handle_query_persists_verifier(self, tmp_path):
        """handle_query should persist verifier result when available."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        mock_ver_store = MagicMock()
        rt.verifier_store = mock_ver_store
        result = rt.handle_query("what is 2 + 2?")
        if result.get("executed"):
            mock_ver_store.save_result.assert_called()

    def test_handle_query_persists_snapshot(self, tmp_path):
        """handle_query should persist the world snapshot."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        mock_world_store = MagicMock()
        rt.world_store = mock_world_store
        rt.handle_query("what is 2 + 2?")
        mock_world_store.save_snapshot.assert_called()

    def test_execute_mission_persists_snapshots(self, tmp_path):
        """execute_mission should persist both before and after snapshots."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        mock_world_store = MagicMock()
        rt.world_store = mock_world_store
        rt.execute_mission("observe", "test mission")
        assert mock_world_store.save_snapshot.call_count >= 2

    def test_execute_mission_persists_case(self, tmp_path):
        """execute_mission should persist the case trajectory."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        mock_case_store = MagicMock()
        rt.case_store = mock_case_store
        rt.execute_mission("observe", "test mission")
        mock_case_store.save_case.assert_called_once()

    def test_persistence_failure_does_not_break_query(self, tmp_path):
        """If persistence fails, handle_query should still return results."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        broken_store = MagicMock()
        broken_store.save_case.side_effect = RuntimeError("DB locked")
        broken_store.save_snapshot.side_effect = RuntimeError("DB locked")
        broken_store.save_result.side_effect = RuntimeError("DB locked")
        rt.case_store = broken_store
        rt.world_store = broken_store
        rt.verifier_store = broken_store
        result = rt.handle_query("what is 2 + 2?")
        assert "intent" in result

    def test_persistence_failure_does_not_break_mission(self, tmp_path):
        """If persistence fails, execute_mission should still return results."""
        from waggledance.core.autonomy.runtime import AutonomyRuntime
        rt = AutonomyRuntime(profile="test")
        broken_store = MagicMock()
        broken_store.save_case.side_effect = RuntimeError("DB locked")
        broken_store.save_snapshot.side_effect = RuntimeError("DB locked")
        rt.case_store = broken_store
        rt.world_store = broken_store
        result = rt.execute_mission("observe", "test mission")
        assert "goal_id" in result


# ── Literal-True persisted pass flags (fail-closed) ──────────────

class _ExplosiveStr(str):
    """A JSON-serialisable value whose truthiness must never be consulted."""

    def __bool__(self):  # pragma: no cover - reaching this IS the failure
        raise AssertionError(
            "truthiness of a persisted pass flag must not be evaluated")


_NOT_LITERAL_TRUE_PASSED = [
    "false", "true", "True", "yes", 1, 2, 1.0, [0], ["passed"],
    {"passed": True}, _ExplosiveStr("true"),
]


class TestSQLiteVerifierStoreLiteralPass:
    """The indexed ``passed`` column must follow the literal-True rule."""

    def setup_method(self):
        self.store = SQLiteVerifierStore(db_path=":memory:")

    def teardown_method(self):
        self.store.close()

    @pytest.mark.parametrize("value", _NOT_LITERAL_TRUE_PASSED, ids=repr)
    def test_non_literal_true_is_indexed_as_not_passed(self, value):
        rid = self.store.save_result(
            {"passed": value, "confidence": 0.9},
            action_id="act-1", capability_id="solve.math")
        assert self.store.list_results(passed=True) == []
        failed = self.store.list_results(passed=False)
        assert [r["result_id"] for r in failed] == [rid]
        assert failed[0]["passed"] is False
        assert self.store.pass_rate() == 0.0
        assert self.store.pass_rate(capability_id="solve.math") == 0.0
        stats = self.store.stats()
        assert (stats["passed"], stats["failed"]) == (0, 1)
        assert stats["pass_rate"] == 0.0
        # The raw payload is still preserved verbatim for the audit trail.
        assert self.store.get_result(rid)["passed"] == value

    def test_literal_true_passes_missing_and_false_do_not(self):
        rid_true = self.store.save_result({"passed": True}, action_id="t")
        self.store.save_result({"confidence": 0.9}, action_id="missing")
        self.store.save_result({"passed": False}, action_id="f")
        passed = self.store.list_results(passed=True)
        assert [r["result_id"] for r in passed] == [rid_true]
        assert passed[0]["passed"] is True
        assert len(self.store.list_results(passed=False)) == 2
        assert self.store.pass_rate() == pytest.approx(1 / 3)
        assert self.store.stats()["passed"] == 1

    def test_pass_rate_ignores_truthy_stand_ins_beside_a_real_pass(self):
        self.store.save_result({"passed": True}, action_id="real")
        for stand_in in ("false", 1, [0]):
            self.store.save_result({"passed": stand_in}, action_id="stand-in")
        assert self.store.pass_rate() == pytest.approx(0.25)
        stats = self.store.stats()
        assert (stats["total"], stats["passed"], stats["failed"]) == (4, 1, 3)


class TestSQLiteCaseStoreLiteralVerifierPass:
    """The indexed ``verifier_passed`` column must follow the literal-True rule."""

    def setup_method(self):
        self.store = SQLiteCaseStore(db_path=":memory:")

    def teardown_method(self):
        self.store.close()

    @staticmethod
    def _case(tid, verifier_result, intent="solve"):
        case = {
            "trajectory_id": tid,
            "goal": {"type": "SOLVE", "description": "test"},
            "quality_grade": "gold",
            "profile": "cottage",
            "selected_capabilities": [{"capability_id": "solve.math"}],
        }
        if verifier_result is not None:
            case["verifier_result"] = verifier_result
        return case

    @pytest.mark.parametrize("value", _NOT_LITERAL_TRUE_PASSED, ids=repr)
    def test_non_literal_true_verifier_pass_is_indexed_false(self, value):
        self.store.save_case(
            self._case("t1", {"passed": value, "confidence": 0.9}),
            intent="solve")
        cases = self.store.list_cases()
        assert len(cases) == 1
        assert cases[0]["verifier_passed"] is False
        # The raw payload is still preserved verbatim.
        assert self.store.get_case("t1")["verifier_result"]["passed"] == value

    def test_literal_true_passes_missing_and_false_do_not(self):
        self.store.save_case(
            self._case("t-true", {"passed": True, "confidence": 0.9}),
            intent="i-true")
        self.store.save_case(self._case("t-none", None), intent="i-none")
        self.store.save_case(
            self._case("t-missing", {"confidence": 0.9}), intent="i-missing")
        self.store.save_case(
            self._case("t-false", {"passed": False, "confidence": 0.9}),
            intent="i-false")
        flags = {
            intent: self.store.list_cases(intent=intent)[0]["verifier_passed"]
            for intent in ("i-true", "i-none", "i-missing", "i-false")
        }
        assert flags == {"i-true": True, "i-none": False,
                         "i-missing": False, "i-false": False}


def test_mixed_verifier_flags_survive_reopen_without_rewriting_history(tmp_path):
    db = str(tmp_path / "legacy.db")
    cases = SQLiteCaseStore(db)
    results = SQLiteVerifierStore(db)
    for i, value in enumerate((True, "false", 1, False, None, [], {}, "true")):
        name = f"a{i}"
        results.save_result({"passed": value}, action_id=name, capability_id="old")
        cases.save_case({"trajectory_id": name, "verifier_result": {"passed": value}})
    # Simulate the old positive index, including ambiguous/corrupt legacy payloads.
    with results._conn as conn:
        conn.execute("UPDATE verifier_results SET passed=1")
        conn.execute("UPDATE verifier_results SET data=? WHERE action_id='a5'",
                     ('{"passed":true,"passed":false}',))
        conn.execute("UPDATE verifier_results SET data=? WHERE action_id='a6'",
                     ('{"passed":false,"passed":true}',))
        conn.execute("UPDATE verifier_results SET data='{' WHERE action_id='a7'")
    with cases._conn as conn:
        conn.execute("UPDATE case_trajectories SET verifier_passed=1")
        conn.execute("UPDATE case_trajectories SET data=? WHERE trajectory_id='a7'",
                     ('{"verifier_result":{},"verifier_result":{"passed":true}}',))
    old = results._conn.execute("SELECT * FROM verifier_results ORDER BY action_id").fetchall()
    old_cases = cases._conn.execute("SELECT * FROM case_trajectories ORDER BY trajectory_id").fetchall()
    cases.close()
    results.close()
    cases = SQLiteCaseStore(db)
    results = SQLiteVerifierStore(db)
    try:
        for i, value in enumerate((True, "false")):
            name = f"b{i}"
            results.save_result({"passed": value}, action_id=name, capability_id="new")
            cases.save_case({"trajectory_id": name, "verifier_result": {"passed": value}})
        assert {r["action_id"] for r in results.list_results(passed=True)} == {"a0", "b0"}
        assert {r["trajectory_id"] for r in cases.list_cases() if r["verifier_passed"]} == {"a0", "b0"}
        assert len(results.list_results(passed=False)) == 8
        assert results.list_results(capability_id="old", passed=True, limit=1)[0]["action_id"] == "a0"
        assert results.pass_rate("old") == 1 / 8
        assert results.pass_rate() == results.stats()["pass_rate"] == 0.2
        assert results.stats()["failed"] == 8
        assert results._conn.execute(
            "SELECT * FROM verifier_results WHERE capability_id='old' ORDER BY action_id"
        ).fetchall() == old
        assert cases._conn.execute(
            "SELECT * FROM case_trajectories WHERE trajectory_id LIKE 'a%' ORDER BY trajectory_id"
        ).fetchall() == old_cases
    finally:
        results.close()
        cases.close()


@pytest.mark.parametrize("meta,expected", [
    ({"valid": 1}, 1), ({"score": float("nan")}, 0), ({1: 2, "1": 3}, 0),
])
def test_new_verdict_indexes_match_serialized_evidence(meta, expected):
    verdict = {"passed": True, "meta": meta}
    cases = SQLiteCaseStore(db_path=":memory:")
    results = SQLiteVerifierStore(db_path=":memory:")
    try:
        cases.save_case({"trajectory_id": "test", "verifier_result": verdict}, intent="solve")
        results.save_result(verdict, action_id="test")
        flags = (
            cases._conn.execute("SELECT verifier_passed FROM case_trajectories").fetchone()[0],
            results._conn.execute("SELECT passed FROM verifier_results").fetchone()[0],
        )
        assert flags == (expected, expected)
        assert cases.list_cases()[0]["verifier_passed"] is bool(expected)
        assert results.list_results()[0]["passed"] is bool(expected)
    finally:
        cases.close()
        results.close()
