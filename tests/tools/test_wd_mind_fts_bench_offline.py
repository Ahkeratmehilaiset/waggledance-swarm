# SPDX-License-Identifier: BUSL-1.1
"""Synthetic offline regressions for FTS5 vs. filtered direct log-scan benchmark.

Verifies exact parity, accuracy, Finnish compound handling, long filenames and
identifiers (>= 16 chars), microsecond NFKC parity (U+00B5 vs. U+03BC),
RCO/safety exclusions, scope isolation, fail-closed tamper/withdrawal handling,
and CLI contract strictly on synthetic temporary data (never live logs).
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import wd_mind_filtered_direct as direct
from tools import wd_mind_fts_bench_offline as bench
from tools import wd_mind_fts_candidates as fts


@pytest.fixture(scope="module")
def shared_corpus(tmp_path_factory: pytest.TempPathFactory) -> bench.SyntheticCorpus:
    root = tmp_path_factory.mktemp("wd_mind_fts_bench_corpus")
    return bench.build_synthetic_corpus(root, filler_rows=300, seed=20270101)


def test_full_offline_benchmark_parity_and_accuracy(tmp_path: Path) -> None:
    report = bench.run_offline_benchmark(
        work_dir=tmp_path / "bench",
        filler_rows=300,
        iterations=2,
        seed=20270101,
    )
    assert report["schema"] == bench.SCHEMA
    assert report["authority"] == "none"
    assert report["synthetic_only"] is True
    assert report["live_data_read"] is False
    assert report["no_raw_fallback"] is True
    assert report["overall_ok"] is True

    summary = report["summary"]
    assert summary["total_cases"] == len(bench.default_bench_cases())
    assert summary["passed_cases"] == summary["total_cases"]
    assert summary["parity_mismatches"] == 0
    assert summary["accuracy_mismatches"] == 0
    assert summary["false_positives_total"] == 0
    assert summary["false_negatives_total"] == 0
    assert summary["forbidden_hits_total"] == 0
    assert report["corpus"]["forbidden_needles_in_index"] == []
    assert report["corpus"]["index_build_ms"] >= 0.0
    assert summary["direct_total_median_ms"] >= 0.0
    assert summary["fts_total_median_ms"] >= 0.0
    assert summary["aggregate_speedup_ratio"] >= 0.0


@pytest.mark.parametrize(
    ("query", "expected_tag"),
    [
        ("käynnistyslokitarkistus", "fi_compound_startup"),
        ("ylivuotolaskuri", "fi_compound_startup"),
        ("hälytyskapasiteetti", "fi_compound_startup"),
        ("KÄYNNISTYSLOKITARKISTUS", "fi_compound_startup"),
        ("suomenkielinen_tarkistuspolku", "fi_compound_long_ident"),
        ("lukittunut_ylivuototila", "fi_compound_long_ident"),
        ("turvakynnysarvo jälkitarkistusrivi", "fi_compound_long_ident"),
    ],
)
def test_finnish_compounds_exact_parity(
    shared_corpus: bench.SyntheticCorpus, query: str, expected_tag: str
) -> None:
    case = bench.BenchCase(
        case_id=f"fi_{expected_tag}",
        category="finnish_compound",
        query=query,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        expected_status="FOUND",
        expected_tags=(expected_tag,),
    )
    res = bench.evaluate_bench_case(shared_corpus, case, iterations=1)
    assert res["parity_ok"] is True, res
    assert res["accuracy_ok"] is True, res
    assert res["direct_hit_count"] == 1 and res["fts_hit_count"] == 1


@pytest.mark.parametrize(
    ("query", "expected_tag"),
    [
        ("wd_bridge_mind_session.py", "filename_mind_session"),
        ("create_selected_row_resolver", "filename_mind_session"),
        ("Invoke-WdMindStartupRead.ps1", "filename_startup_ps1"),
        ("Restore-WdMindDateTimeText", "filename_startup_ps1"),
        ("test_wd_mind_filtered_fts_join.py", "filename_startup_ps1"),
        ("Get-WdSwarmParallelStatus.ps1", "filename_startup_ps1"),
    ],
)
def test_long_filenames_and_identifiers_not_blinded(
    shared_corpus: bench.SyntheticCorpus, query: str, expected_tag: str
) -> None:
    # Every identifier here is >= 16 chars, guarding against legacy token-redaction blindness.
    assert len(query) >= 16
    case = bench.BenchCase(
        case_id=f"ident_{expected_tag}",
        category="filename_identifier",
        query=query,
        reader_lane="codex-lead-1",
        reader_scope="builders_shared",
        expected_status="FOUND",
        expected_tags=(expected_tag,),
    )
    res = bench.evaluate_bench_case(shared_corpus, case, iterations=1)
    assert res["parity_ok"] is True, res
    assert res["accuracy_ok"] is True, res
    assert res["direct_hit_count"] == 1 and res["fts_hit_count"] == 1


@pytest.mark.parametrize(
    ("query", "expected_tag"),
    [
        # Micro sign U+00B5 in corpus queried with Greek mu U+03BC and vice versa (NFKC parity)
        ("42 \u03bcs", "micro_sign_u00b5"),
        ("42 \u00b5s", "micro_sign_u00b5"),
        ("17 \u00b5s", "greek_mu_u03bc"),
        ("17 \u03bcs", "greek_mu_u03bc"),
        ("125\u00b5s", "greek_mu_u03bc"),
        ("125\u03bcs", "greek_mu_u03bc"),
        # Finnish 'on' following 'token' / 'secret' must NOT silently drop rows
        ("token validi", "micro_sign_u00b5"),
        ("secret selvä", "greek_mu_u03bc"),
    ],
)
def test_microseconds_nfkc_and_finnish_on_parity(
    shared_corpus: bench.SyntheticCorpus, query: str, expected_tag: str
) -> None:
    case = bench.BenchCase(
        case_id=f"mu_{expected_tag}",
        category="microseconds_mu",
        query=query,
        reader_lane="fable-5",
        reader_scope="builders_shared",
        expected_status="FOUND",
        expected_tags=(expected_tag,),
    )
    res = bench.evaluate_bench_case(shared_corpus, case, iterations=1)
    assert res["parity_ok"] is True, res
    assert res["accuracy_ok"] is True, res
    assert res["direct_hit_count"] == 1 and res["fts_hit_count"] == 1


@pytest.mark.parametrize(
    ("query", "forbid_tag"),
    [
        ("rco_excl_author_canary_alpha", "excl_rco1_author"),
        ("rco_excl_author_canary_alpha2", "excl_rco2_author"),
        ("rco_excl_routed_canary_beta", "excl_rco_routed_to"),
        ("rco_excl_status_canary_gamma", "excl_rco_status_pass"),
        ("rco_excl_status_canary_veto", "excl_rco_status_veto"),
        ("rco_excl_payload_canary_delta", "excl_rco_payload_key"),
        ("nonbuilder_excl_canary_epsilon", "excl_nonbuilder_author"),
        ("quarantine_excl_canary_zeta", "excl_quarantined_status"),
        ("age_excl_canary_eta_59s", "excl_too_young_59s"),
        ("age_excl_canary_eta_future", "excl_future_ts"),
        ("removed_ref_excl_canary_theta", "excl_policy_removed_ref"),
        ("qtask_excl_canary_iota", "excl_quarantined_task"),
        ("secret_excl_canary_kappa", "excl_secret_row"),
        ("pii_excl_canary_lambda", "excl_pii_email_row"),
        ("sealed_excl_canary_mu", "excl_sealed_row"),
    ],
)
def test_rco_and_safety_exclusions_never_return_hits(
    shared_corpus: bench.SyntheticCorpus, query: str, forbid_tag: str
) -> None:
    for reader_lane in ("gemini-build-1", "claude-rco-1"):
        case = bench.BenchCase(
            case_id=f"excl_{forbid_tag}_{reader_lane}",
            category="rco_exclusion",
            query=query,
            reader_lane=reader_lane,
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            expected_tags=(),
            forbid_tags=(forbid_tag,),
        )
        res = bench.evaluate_bench_case(shared_corpus, case, iterations=1)
        assert res["parity_ok"] is True, res
        assert res["accuracy_ok"] is True, res
        assert res["direct_hit_count"] == 0 and res["fts_hit_count"] == 0
        assert res["forbidden_hit_count"] == 0


def test_secret_and_pii_bytes_absent_from_sqlite_index(
    shared_corpus: bench.SyntheticCorpus,
) -> None:
    assert shared_corpus.forbidden_needles_found == ()
    blob = shared_corpus.index_path.read_bytes()
    for needle in bench.FORBIDDEN_INDEX_NEEDLES:
        assert needle not in blob


def test_own_scope_isolation_and_unauthorized_reader_refusal(
    shared_corpus: bench.SyntheticCorpus,
) -> None:
    own_hit = bench.evaluate_bench_case(
        shared_corpus,
        bench.BenchCase(
            case_id="own_gemini_hit",
            category="scope_own",
            query="kvartsirekisteri_gemini_yksityisrivi",
            reader_lane="gemini-build-1",
            reader_scope="own",
            expected_status="FOUND",
            expected_tags=("own_scope_gemini_only",),
            forbid_tags=("own_scope_fable_only",),
        ),
        iterations=1,
    )
    assert own_hit["parity_ok"] is True and own_hit["accuracy_ok"] is True

    own_miss = bench.evaluate_bench_case(
        shared_corpus,
        bench.BenchCase(
            case_id="own_gemini_miss_fable",
            category="scope_own",
            query="kvartsirekisteri_fable_yksityisrivi",
            reader_lane="gemini-build-1",
            reader_scope="own",
            expected_status="NOT_FOUND",
            forbid_tags=("own_scope_fable_only",),
        ),
        iterations=1,
    )
    assert own_miss["parity_ok"] is True and own_miss["accuracy_ok"] is True

    unauth = bench.evaluate_bench_case(
        shared_corpus,
        bench.BenchCase(
            case_id="unauth_reader",
            category="security_refusal",
            query="käynnistyslokitarkistus",
            reader_lane="unknown-lane",
            reader_scope="builders_shared",
            expected_status="REFUSED",
            expected_refusal_reason="reader_unknown",
        ),
        iterations=1,
    )
    assert unauth["parity_ok"] is True and unauth["accuracy_ok"] is True


def test_fail_closed_on_tampered_index_no_raw_fallback(tmp_path: Path) -> None:
    corpus = bench.build_synthetic_corpus(tmp_path / "tamper", filler_rows=40, seed=7)
    con = sqlite3.connect(str(corpus.index_path))
    try:
        con.execute("UPDATE meta SET internal_format_version = 'exact_tier_v1'")
        con.commit()
    finally:
        con.close()

    with pytest.raises(direct.FilteredDirectRefused) as exc_info:
        fts.query_fresh_verified(
            corpus.index_dir,
            "käynnistyslokitarkistus",
            source_path=corpus.source_path,
            anchor=corpus.anchor,
            policy=corpus.policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            reference_time_utc=corpus.reference_time_utc,
            min_eligible_age_seconds=direct.MIN_ELIGIBLE_AGE_SECONDS,
        )
    assert str(exc_info.value) == "index_not_ready_rebuild_required"


def test_withdrawal_removes_row_from_both_paths_consistently(tmp_path: Path) -> None:
    corpus = bench.build_synthetic_corpus(tmp_path / "withdraw", filler_rows=40, seed=11)
    target_offset = corpus.tag_to_offset["fi_compound_startup"]
    target_sha = corpus.tag_to_sha256["fi_compound_startup"]

    fts.withdraw(
        corpus.index_path,
        policy_sha256=corpus.policy.policy_sha256(),
        source_offset=target_offset,
        log_end=corpus.source_bytes,
    )
    updated_policy = direct.build_default_five_builder_policy(
        reader_permissions=bench.DEFAULT_READER_PERMISSIONS,
        removed_source_refs=(
            corpus.tag_to_sha256["excl_policy_removed_ref"],
            target_sha,
        ),
        quarantined_task_ids=(bench.QUARANTINED_TASK_ID,),
        extra_blocked_markers=bench.RUNTIME_SEALED_MARKERS,
    )
    direct_res = direct.search_filtered_direct(
        source_path=corpus.source_path,
        anchor=corpus.anchor,
        policy=updated_policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        query="käynnistyslokitarkistus",
        reference_time_utc=corpus.reference_time_utc,
        min_eligible_age_seconds=direct.MIN_ELIGIBLE_AGE_SECONDS,
        synthetic_only=True,
    )
    assert direct_res["status"] == "NOT_FOUND"
    assert direct_res["results"] == []

    # Under the original policy, the FTS5 row was withdrawn so query_verified returns NOT_FOUND.
    fts_res = fts.query_verified(
        corpus.index_path,
        "käynnistyslokitarkistus",
        source_path=corpus.source_path,
        anchor=corpus.anchor,
        policy=corpus.policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        reference_time_utc=corpus.reference_time_utc,
        min_eligible_age_seconds=direct.MIN_ELIGIBLE_AGE_SECONDS,
    )
    assert fts_res["status"] == "NOT_FOUND"
    assert fts_res["results"] == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"filler_rows": -1},
        {"filler_rows": bench.MAX_FILLER_ROWS + 1},
        {"iterations": 0},
        {"iterations": bench.MAX_ITERATIONS + 1},
        {"max_results": 0},
        {"max_results": direct.MAX_SELECTED_ROWS + 1},
        {"cases": ()},
    ],
)
def test_invalid_benchmark_parameters_refused(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        bench.run_offline_benchmark(**kwargs)


def test_cli_offline_benchmark_end_to_end() -> None:
    script = _REPO_ROOT / "tools" / "wd_mind_fts_bench_offline.py"
    proc = subprocess.run(
        [sys.executable, "-B", str(script), "--filler-rows", "200", "--iterations", "1", "--json"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["schema"] == bench.SCHEMA
    assert data["authority"] == "none"
    assert data["synthetic_only"] is True
    assert data["live_data_read"] is False
    assert data["overall_ok"] is True
    assert data["summary"]["parity_mismatches"] == 0
    assert data["summary"]["accuracy_mismatches"] == 0
    assert data["corpus"]["filler_rows"] == 200

    bad = subprocess.run(
        [sys.executable, "-B", str(script), "--filler-rows", "-5"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad.returncode == 2
    assert bad.stdout == ""


def test_bench_policy_carries_the_runtime_sealed_markers_and_the_old_policy_is_another_policy(
    tmp_path: Path,
) -> None:
    from tools import wd_mind_content_query_readonly as reader

    assert bench.RUNTIME_SEALED_MARKERS == reader.SEALED_MARKERS
    assert len(set(bench.RUNTIME_SEALED_MARKERS)) == 4
    corpus = bench.build_synthetic_corpus(tmp_path / "floor", filler_rows=0, seed=bench.DEFAULT_SEED)
    assert set(corpus.policy.extra_blocked_markers) == set(bench.RUNTIME_SEALED_MARKERS)
    # The bench policy before this change: the same fields without the four markers.
    old_policy = direct.build_default_five_builder_policy(
        reader_permissions=bench.DEFAULT_READER_PERMISSIONS,
        removed_source_refs=sorted(corpus.policy.removed_source_refs),
        quarantined_task_ids=(bench.QUARANTINED_TASK_ID,),
    )
    assert old_policy.policy_sha256() != corpus.policy.policy_sha256()
    case = bench.default_bench_cases()[0]
    current = fts.query_fresh_verified(
        corpus.index_dir, case.query, source_path=corpus.source_path, anchor=corpus.anchor,
        policy=corpus.policy, reader_lane=case.reader_lane, reader_scope=case.reader_scope,
        reference_time_utc=corpus.reference_time_utc)
    assert current["policy_sha256"] == corpus.policy.policy_sha256()
    # The index is bound to the policy digest, so the old policy cannot read it.
    with pytest.raises(direct.FilteredDirectRefused) as caught:
        fts.query_fresh_verified(
            corpus.index_dir, case.query, source_path=corpus.source_path, anchor=corpus.anchor,
            policy=old_policy, reader_lane=case.reader_lane, reader_scope=case.reader_scope,
            reference_time_utc=corpus.reference_time_utc)
    assert type(caught.value) is direct.FilteredDirectRefused
    assert caught.value.code == "index_not_ready_rebuild_required"
