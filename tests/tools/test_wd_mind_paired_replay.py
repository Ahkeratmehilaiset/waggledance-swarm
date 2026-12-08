"""Synthetic paired replay and provenance boundary tests."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from tools import wd_mind_paired_replay as replay


AS_OF = "2026-01-10T12:00:00Z"


def write_jsonl(path, rows):
    path.write_bytes(b"".join(replay.json_bytes(row) for row in rows))


def read_jsonl(path):
    return [json.loads(row) for row in path.read_text(encoding="utf-8").splitlines()]


def example(root):
    root.mkdir(exist_ok=True)
    paths = {name: root / name for name in
             ("manifest.json", "sources.jsonl", "scope.json", "provenance.jsonl", "runs.jsonl",
              "labels.json", "grades.jsonl", "prepared", "scorecard.json")}
    sources = [{"agent": "planning", "ts_utc": "2026-01-10T09:00:00Z", "text": "Noon"},
               {"agent": "planning", "ts_utc": "2026-01-10T09:01:00Z", "text": "Gauge calibration"},
               {"agent": "workshop", "ts_utc": "2026-01-10T09:02:00Z", "text": "Restricted"},
               {"agent": "planning", "ts_utc": "2026-01-10T13:00:00Z", "text": "Future"}]
    window, reason, restricted, future = [
        replay.sha256(replay.json_bytes(row)[:-1]) for row in sources
    ]
    write_jsonl(paths["sources.jsonl"], sources)
    policy = {"recipient_id": "planning-reader", "allowed_authors": ["planning"]}
    paths["scope.json"].write_bytes(replay.json_bytes(policy))
    labels = {"schema": replay.LABEL_SCHEMA, "cases": [
        {"case_id": key, "expected": expected, "gold_source_ids": gold}
        for key, expected, gold in (("q1", "answer", [window]), ("q2", "answer", [reason]),
                                    ("q3", "abstain", []))
    ]}
    paths["labels.json"].write_bytes(replay.json_bytes(labels))

    def digest(name):
        return replay.sha256(paths[name].read_bytes())

    verdicts = [
        {"case_id": key, "recipient_id": policy["recipient_id"], "source_event_sha256": ref,
         "prefix_sha256": digest("sources.jsonl"), "scope_sha256": digest("scope.json"),
         "as_of": AS_OF, "verdict": "admissible"}
        for key, ref in [("q1", window), ("q2", reason), ("q2", restricted), ("q2", future)]
    ]
    write_jsonl(paths["provenance.jsonl"], verdicts)
    manifest = {
        "schema": replay.SCHEMA, "dataset_id": "synthetic-harbour-drill", "as_of": AS_OF,
        "prefix_cursor_bytes": paths["sources.jsonl"].stat().st_size,
        "source_file": "sources.jsonl", "prefix_sha256": digest("sources.jsonl"),
        "scope_file": "scope.json", "scope_sha256": digest("scope.json"),
        "provenance_file": "provenance.jsonl", "provenance_sha256": digest("provenance.jsonl"),
        "label_sha256": digest("labels.json"), "top_k": 5, "max_bytes": 64,
        "arms": {"direct": "expected", "mind": "unmeasured", "combined": "unmeasured"},
        "cases": [
            {"case_id": key, "language": language, "need": need, "recipient_id": policy["recipient_id"],
             "set": "synthetic", "split": "fixture", "question": question}
            for key, language, need, question in (
                ("q1", "en", "state", "When?"), ("q2", "fi", "recall", "Miksi?"),
                ("q3", "fi", "recall", "Kuka allekirjoitti?"))
        ],
    }
    paths["manifest.json"].write_bytes(replay.json_bytes(manifest))
    runs = [make_run("q1", "direct", "answered", "Noon", [window]),
            make_run("q2", "direct", "answered", "Rain", [reason]),
            make_run("q3", "direct", "abstain")]
    write_jsonl(paths["runs.jsonl"], runs)
    return paths, manifest, runs, (window, reason, restricted, future)


def make_run(case, arm, outcome, answer=None, refs=(), elapsed=None, kind="unknown"):
    return {"case_id": case, "arm": arm, "outcome": outcome, "answer": answer,
            "source_event_sha256": list(refs), "delivered_bytes": 5 if refs else 0,
            "elapsed_ms": elapsed, "timing_kind": kind}


def prepare(paths):
    replay.prepare(paths["manifest.json"], paths["runs.jsonl"], paths["prepared"])


def grade(paths):
    rows = read_jsonl(paths["prepared"] / "grading.jsonl")
    grades = [{"trial_id": row["trial_id"],
               "answer_atoms_ok": None if row["answer"] is None else row["answer"] != "Rain"}
              for row in rows]
    write_jsonl(paths["grades.jsonl"], grades)


def score(paths):
    return replay.score(paths["manifest.json"], paths["prepared"], paths["labels.json"],
                        paths["grades.jsonl"], paths["scorecard.json"])


def test_cli_blinds_arms_and_scores_wrong_answer_separately_from_source_hit(tmp_path):
    paths, _, _, _ = example(tmp_path)
    executable = [sys.executable, "-B", str(Path(replay.__file__))]
    subprocess.run(executable + ["prepare", "--manifest", paths["manifest.json"],
                   "--runs", paths["runs.jsonl"], "--out-dir", paths["prepared"]], check=True)
    blind_path = paths["prepared"] / "grading.jsonl"
    blind = blind_path.read_bytes()
    assert all(set(row) == {"trial_id", "question", "answer"} for row in read_jsonl(blind_path))
    prepare(paths)
    assert blind_path.read_bytes() == blind

    grade(paths)
    subprocess.run(executable + ["score", "--manifest", paths["manifest.json"], "--prepared", paths["prepared"],
                   "--labels", paths["labels.json"], "--grades", paths["grades.jsonl"],
                   "--out", paths["scorecard.json"]], check=True)
    raw = paths["scorecard.json"].read_bytes()
    result = score(paths)
    assert paths["scorecard.json"].read_bytes() == raw
    assert b"Rain" not in raw and b"When?" not in raw
    assert result["arms"]["direct"]["strict_pass"] == 1
    assert result["arms"]["direct"]["source_hit"] == 2
    assert result["arms"]["direct"]["negative_pass"] == 1
    assert result["strata"]["need"]["recall"]["arms"]["direct"]["strict_pass"] == 0
    assert result["arms"]["mind"]["run_state"] == "NOT_RUN"
    assert result["arms"]["mind"]["strict_denominator"] is None
    assert result["pairwise"]["direct_vs_mind"] is None
    assert result["arms"]["direct"]["delivery_byte_basis_counts"] == {
        "verified": 0, "declared_only": 3, "no_record": 0}
    assert result["arms"]["mind"]["delivery_byte_basis_counts"] == {
        "verified": 0, "declared_only": 0, "no_record": 3}


def test_utf8_context_witness_counts_bytes_separately_from_answer(tmp_path):
    paths, manifest, runs, _ = example(tmp_path)
    evidence = "Mökki".encode("utf-8")
    assert len(evidence) == 6
    (tmp_path / "context.txt").write_bytes(evidence)
    runs[0].update(answer="Noon, as stated in the inspection memo.", delivered_bytes=6,
                   delivered_context_file="context.txt", delivered_context_sha256=replay.sha256(evidence))
    write_jsonl(paths["runs.jsonl"], runs)
    prepare(paths)
    grade(paths)
    result = score(paths)
    assert result["delivery_budget"] == {"unit": "utf8_evidence_context_bytes", "max_bytes": manifest["max_bytes"]}
    assert result["arms"]["direct"]["delivery_byte_basis_counts"] == {
        "verified": 1, "declared_only": 2, "no_record": 0}
    assert result["arms"]["direct"]["strict_denominator"] == 2
    assert evidence not in (paths["prepared"] / "grading.jsonl").read_bytes()
    assert evidence not in paths["scorecard.json"].read_bytes()

    (tmp_path / "context.txt").write_bytes(b"edited")
    with pytest.raises(replay.ReplayError, match="artifact digest mismatch"):
        score(paths)


def test_utf8_context_cannot_be_underreported_to_fit_budget(tmp_path):
    paths, manifest, runs, _ = example(tmp_path)
    evidence = "Mökki".encode("utf-8")
    (tmp_path / "context.txt").write_bytes(evidence)
    manifest["max_bytes"] = 4
    paths["manifest.json"].write_bytes(replay.json_bytes(manifest))
    runs[0].update(delivered_bytes=4, delivered_context_file="context.txt",
                   delivered_context_sha256=replay.sha256(evidence))
    write_jsonl(paths["runs.jsonl"], runs)
    with pytest.raises(replay.ReplayError, match="delivery byte count"):
        prepare(paths)

    runs[0]["delivered_bytes"] = len(evidence)
    write_jsonl(paths["runs.jsonl"], runs)
    with pytest.raises(replay.ReplayError, match="run exceeds byte budget"):
        prepare(paths)


@pytest.mark.parametrize(("damage", "reason"), [
    ("missing_digest", "missing file or digest"),
    ("invalid_utf8", "delivery evidence is not valid UTF-8"),
])
def test_invalid_delivery_witness_cannot_be_treated_as_declared_only(tmp_path, damage, reason):
    paths, _, runs, _ = example(tmp_path)
    evidence = b"\xff"
    (tmp_path / "context.txt").write_bytes(evidence)
    runs[0].update(delivered_bytes=len(evidence), delivered_context_file="context.txt")
    if damage == "invalid_utf8":
        runs[0]["delivered_context_sha256"] = replay.sha256(evidence)
    write_jsonl(paths["runs.jsonl"], runs)
    with pytest.raises(replay.ReplayError, match=reason):
        prepare(paths)


def test_paired_arms_keep_nonresponse_refusal_timeout_and_replay_timing_distinct(tmp_path):
    paths, manifest, runs, (window, reason, _, _) = example(tmp_path)
    manifest["arms"].update(mind="expected", combined="expected")
    paths["manifest.json"].write_bytes(replay.json_bytes(manifest))
    runs += [
        make_run("q1", "mind", "refused"),
        make_run("q2", "mind", "timeout", elapsed=80, kind="measured"),
        make_run("q1", "combined", "answered", "Noon", [window], elapsed=10, kind="measured"),
        make_run("q2", "combined", "answered", "Gauge calibration", [reason], elapsed=99, kind="replayed"),
        make_run("q3", "combined", "abstain"),
    ]
    write_jsonl(paths["runs.jsonl"], runs)
    prepare(paths)
    grade(paths)
    result = score(paths)
    assert result["arms"]["mind"]["outcomes"] == {"refused": 1, "timeout": 1, "nonresponse": 1}
    assert result["arms"]["mind"]["strict_denominator"] == 2
    assert result["arms"]["mind"]["strict_graded"] == 2
    assert result["arms"]["mind"]["strict_ungraded"] == 0
    assert result["arms"]["mind"]["p95_ms"] == 80
    assert result["arms"]["combined"]["p95_ms"] == 10
    assert result["pairwise"]["direct_vs_combined"] == {
        "pairs": 2, "candidate_wins": 1, "direct_wins": 0, "ties": 1}


def test_pinned_verdict_is_necessary_but_cannot_admit_restricted_future_or_forged_refs(tmp_path):
    paths, _, runs, (_, reason, restricted, future) = example(tmp_path)
    runs[1]["source_event_sha256"] = [reason, restricted, future, "a" * 64]
    runs[1]["answer"] = "Gauge calibration"
    write_jsonl(paths["runs.jsonl"], runs)
    prepare(paths)
    grade(paths)
    result = score(paths)
    assert result["arms"]["direct"]["inadmissible_citations"] == 3
    assert result["arms"]["direct"]["source_precision_numerator"] == 2
    assert result["arms"]["direct"]["source_precision_denominator"] == 5
    assert result["arms"]["direct"]["strict_pass"] == 1


def test_explicit_stale_verdict_does_not_invalidate_independent_case(tmp_path):
    paths, manifest, runs, (_, reason, _, _) = example(tmp_path)
    verdicts = read_jsonl(paths["provenance.jsonl"])
    verdicts[1].update(verdict="stale", superseded_by=verdicts[0]["source_event_sha256"])
    write_jsonl(paths["provenance.jsonl"], verdicts)
    manifest["provenance_sha256"] = replay.sha256(paths["provenance.jsonl"].read_bytes())
    paths["manifest.json"].write_bytes(replay.json_bytes(manifest))
    runs[1]["answer"] = "Gauge calibration"
    write_jsonl(paths["runs.jsonl"], runs)
    prepare(paths)
    grade(paths)
    direct = score(paths)["arms"]["direct"]
    assert direct["strict_pass"] == direct["source_hit"] == 1
    assert direct["inadmissible_citations"] == 1
    assert runs[1]["source_event_sha256"] == [reason]


def test_candidates_report_source_metrics_without_imputing_answer_quality(tmp_path):
    paths, _, runs, (_, reason, _, _) = example(tmp_path)
    runs[1] = make_run("q2", "direct", "candidates", refs=[reason])
    write_jsonl(paths["runs.jsonl"], runs)
    prepare(paths)
    grade(paths)
    direct = score(paths)["arms"]["direct"]
    assert direct["strict_pass"] is None
    assert direct["strict_denominator"] is None
    assert direct["source_hit"] == 2
    assert direct["strict_graded_pass"] == 1
    assert direct["strict_ungraded"] == 1


def test_paired_candidate_source_hits_report_gains_and_losses(tmp_path):
    paths, manifest, runs, (_, reason, restricted, _) = example(tmp_path)
    manifest["arms"]["mind"] = "expected"
    paths["manifest.json"].write_bytes(replay.json_bytes(manifest))
    runs[1] = make_run("q2", "direct", "timeout")
    runs += [
        make_run("q1", "mind", "candidates", refs=[reason]),
        make_run("q2", "mind", "candidates", refs=[reason, restricted]),
    ]
    write_jsonl(paths["runs.jsonl"], runs)
    prepare(paths)
    grade(paths)

    result = score(paths)
    assert result["source_pairwise"]["direct_vs_mind"] == {
        "pairs": 2, "candidate_wins": 1, "direct_wins": 1, "ties": 0}
    assert result["source_pairwise"]["direct_vs_combined"] is None
    assert result["pairwise"]["direct_vs_mind"] is None
    state_pair = result["strata"]["need"]["state"]["source_pairwise"]["direct_vs_mind"]
    assert state_pair == {"pairs": 1, "candidate_wins": 0, "direct_wins": 1, "ties": 0}


def test_wrong_but_cited_requires_a_wrong_grade_and_admissible_gold_source(tmp_path):
    paths, manifest, runs, (_, reason, restricted, _) = example(tmp_path)
    manifest["arms"]["mind"] = "expected"
    paths["manifest.json"].write_bytes(replay.json_bytes(manifest))
    runs += [
        make_run("q1", "mind", "answered", "Rain", [reason]),
        make_run("q2", "mind", "answered", "Rain", [restricted]),
    ]
    write_jsonl(paths["runs.jsonl"], runs)
    prepare(paths)
    grade(paths)

    result = score(paths)
    assert result["arms"]["direct"]["wrong_but_cited"] == 1
    assert result["arms"]["mind"]["wrong_but_cited"] == 0
    assert result["arms"]["combined"]["wrong_but_cited"] is None
    assert result["strata"]["need"]["recall"]["arms"]["direct"]["wrong_but_cited"] == 1


def test_partial_strict_grades_preserve_passes_and_eligible_denominators(tmp_path):
    paths, manifest, runs, (window, reason, _, _) = example(tmp_path)
    manifest["arms"]["mind"] = "expected"
    paths["manifest.json"].write_bytes(replay.json_bytes(manifest))
    runs += [
        make_run("q1", "mind", "answered", "Noon", [window]),
        make_run("q2", "mind", "answered", "Gauge calibration", [reason]),
    ]
    write_jsonl(paths["runs.jsonl"], runs)
    prepare(paths)
    grade(paths)
    ungraded_id = next(row["trial_id"] for row in read_jsonl(paths["prepared"] / "grading.jsonl")
                       if row["answer"] == "Rain")
    write_jsonl(paths["grades.jsonl"], [row for row in read_jsonl(paths["grades.jsonl"])
                                      if row["trial_id"] != ungraded_id])

    result = score(paths)
    direct = result["arms"]["direct"]
    assert direct["strict_pass"] is None and direct["strict_denominator"] is None
    assert direct["strict_eligible"] == 2
    assert direct["strict_graded"] == 1
    assert direct["strict_ungraded"] == 1
    assert direct["strict_graded_pass"] == 1
    assert direct["wrong_but_cited"] == 0
    assert result["arms"]["combined"]["strict_eligible"] is None
    assert result["arms"]["combined"]["strict_graded_pass"] is None

    assert result["pairwise"]["direct_vs_mind"] is None
    assert result["strict_pairwise_coverage"]["direct_vs_mind"] == {
        "eligible_pairs": 2, "graded_pairs": 1, "ungraded_pairs": 1,
        "candidate_wins": 0, "direct_wins": 0, "ties": 1}
    assert result["strict_pairwise_coverage"]["direct_vs_combined"] is None
    assert result["strata"]["need"]["recall"]["arms"]["direct"]["strict_graded"] == 0
    assert result["strata"]["need"]["recall"]["arms"]["direct"]["strict_ungraded"] == 1


@pytest.mark.parametrize(("field", "value", "error"), [
    ("delivered_bytes", 65, "byte budget"),
    ("source_event_sha256", ["b" * 64] * 2, "repeated source ID"),
    ("source_event_sha256", [f"{i:064x}" for i in range(6)], "citation cap"),
    ("arm", "mind", "unmeasured arm"),
    ("elapsed_ms", -1, "elapsed time"),
])
def test_prepare_refuses_invalid_runs(tmp_path, field, value, error):
    paths, _, rows, _ = example(tmp_path)
    rows[0][field] = value
    write_jsonl(paths["runs.jsonl"], rows)
    with pytest.raises(replay.ReplayError, match=error):
        prepare(paths)


def test_prepare_refuses_duplicate_arm_and_case(tmp_path):
    paths, _, rows, _ = example(tmp_path)
    write_jsonl(paths["runs.jsonl"], [*rows, rows[0]])
    with pytest.raises(replay.ReplayError, match="duplicate case/arm"):
        prepare(paths)


@pytest.mark.parametrize(("name", "message"), [
    ("sources.jsonl", "artifact digest"), ("scope.json", "artifact digest"),
    ("provenance.jsonl", "artifact digest"), ("labels.json", "label commitment"),
])
def test_changed_frozen_input_refused_before_score_output(tmp_path, name, message):
    paths, _, _, _ = example(tmp_path)
    prepare(paths)
    grade(paths)
    paths[name].write_bytes(paths[name].read_bytes() + b"\n")
    with pytest.raises(replay.ReplayError, match=message):
        score(paths)
    assert not paths["scorecard.json"].exists()


def test_answer_tampered_in_scoring_index_rejected(tmp_path):
    paths, _, _, _ = example(tmp_path)
    prepare(paths)
    grade(paths)
    index_path = paths["prepared"] / "index.json"
    index = json.loads(index_path.read_bytes())
    index["trial_index"][0]["run"].update(answer="Different answer", outcome="answered")
    index_path.write_bytes(replay.json_bytes(index))
    with pytest.raises(replay.ReplayError, match="trial ID does not bind"):
        score(paths)
