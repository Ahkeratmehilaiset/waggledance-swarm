"""Use only public synthetic evidence when exercising the replay workflow."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.wd_mind_runtime_process import free_text_question_ok


EXAMPLE = Path(__file__).resolve().parents[1] / "fixtures" / "mind_paired_replay_example.json"
REPLAY = EXAMPLE.parents[2] / "tools" / "wd_mind_paired_replay.py"
PROVENANCE = REPLAY.with_name("wd_mind_answer_provenance.py")


def test_public_cases_fit_the_existing_free_question_route():
    cases = json.loads(EXAMPLE.read_text(encoding="utf-8"))["cases"]
    assert {case["language"] for case in cases} == {"en", "fi"}
    for case in cases:
        assert free_text_question_ok(case["question"])


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _store(path, records, *, lines=False):
    data = b"".join(_encoded(row) + b"\n" for row in records) if lines else _encoded(records)
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _ranker_run_outcomes():
    # Exercise the conversion that an offline producer can copy from the usage note.
    note = (REPLAY.parents[1] / "docs/operations/MIND_PAIRED_REPLAY.md").read_text(encoding="utf-8")
    section = note.split("## Record retrieval outcomes for scoring", 1)[1]
    return json.loads(section.split("```json\n", 1)[1].split("\n```", 1)[0])


@pytest.mark.parametrize("scenario", ["ordinary", "restricted-and-future", "mixed-ranked-citations"])
def test_blinded_harbour_decisions(tmp_path, scenario):
    drill = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    cases = drill["cases"]
    cutoff = drill["cutoff_utc"]
    with_denied_citations = scenario == "restricted-and-future"
    mixed_ranking = scenario == "mixed-ranked-citations"
    if mixed_ranking:
        window = drill["sources"][0]
        window.update(status="answered", in_reply_to_request_id="harbour-window")
        previous = dict(window, key="previous", ts_utc="2026-01-10T08:58:00Z",
                        text="The harbour inspection starts at ten.")
        drill["sources"].insert(0, previous)
    rows = [row for row in drill["sources"] if row["ts_utc"] <= cutoff]
    refs = {row["key"]: hashlib.sha256(_encoded(row)).hexdigest() for row in drill["sources"]}
    sources = tmp_path / "sources.jsonl"
    prefix_hash = _store(sources, rows, lines=True)
    recipient = "planning-reader"
    scope_hash = _store(tmp_path / "scope.json", {"recipient_id": recipient, "allowed_authors": ["planning"]})
    labels = [
        {"case_id": c["id"], "expected": "answer" if c["answer"] else "abstain",
         "gold_source_ids": [refs[key] for key in c["eligible_sources"]]}
        for c in cases
    ]
    label_hash = _store(tmp_path / "labels.json", {"schema": "wd.mind-paired-replay-labels.v1", "cases": labels})
    citations = {"q1": [refs["window"]], "q2": [refs["reason"]], "q3": []}
    if with_denied_citations:
        citations["q1"] += [refs["restricted"], refs["future"]]
    manifest = {
        "schema": "wd.mind-paired-replay.v1", "dataset_id": drill["dataset_id"], "synthetic": True,
        "base_sha": "722a62b734584c0e0d8ed51c08b6db5f916fdbb5",
        "fixture_sha": "47373eb1eb6933ad351c30025b1822a5b78be1d6",
        "as_of": cutoff, "source_file": sources.name, "prefix_cursor_bytes": sources.stat().st_size,
        "prefix_sha256": prefix_hash, "scope_file": "scope.json", "scope_sha256": scope_hash,
        "label_sha256": label_hash, "provenance_file": "provenance.jsonl",
        "top_k": 5, "max_bytes": 1024, "arms": {"direct": "expected", "mind": "unmeasured", "combined": "unmeasured"},
        "cases": [{"case_id": c["id"], "set": "synthetic", "split": "fixture", "language": c["language"],
                   "need": c["need"], "recipient_id": recipient, "question": c["question"]} for c in cases],
    }
    manifest_path = tmp_path / "manifest.json"
    if mixed_ranking:
        manifest["arms"]["mind"] = "expected"
    _store(manifest_path, manifest)
    # The second answer cites the right decision but gives the wrong reason.
    answers = {"q1": "Noon.", "q2": "Sateen vuoksi.", "q3": None}
    evidence_keys = {"q1": "window", "q2": "reason", "q3": "unrelated"}
    visible_text = {row["key"]: row["text"] for row in rows if row["agent"] == "planning"}
    runs = []
    for key, answer in answers.items():
        payload = visible_text[evidence_keys[key]].encode("utf-8")
        context = tmp_path / f"{key}.context.txt"
        context.write_bytes(payload)
        runs.append({
            "case_id": key, "arm": "direct", "answer": answer,
            "outcome": "answered" if answer else "abstain",
            "source_event_sha256": citations[key], "delivered_bytes": len(payload),
            "delivered_context_file": context.name,
            "delivered_context_sha256": hashlib.sha256(payload).hexdigest(),
            "elapsed_ms": None, "timing_kind": "unknown",
        })
    if mixed_ranking:
        from tools.wd_mind_bilingual_rank import rank_bilingual_candidates
        from tools.wd_mind_replay_handoff import integrate

        synthetic_scores = {"previous": 0.85, "window": 0.85, "reason": 0.98}
        candidates = [{"doc_id": refs[row["key"]], "text": row["text"], "score": synthetic_scores[row["key"]]}
                      for row in rows if row["key"] in ("previous", "window", "reason")]
        ranked = rank_bilingual_candidates(cases[0]["question"], candidates,
                                          config={"top_k": 3, "require_sha256_doc_id": True})
        assert ranked["outcome"] == "CANDIDATES"
        assert set(ranked["ranked_doc_ids"]) == {refs[key] for key in ("previous", "window", "reason")}
        runs.append({
            "case_id": "q1", "arm": "mind", "answer": None, "outcome": _ranker_run_outcomes()[ranked["outcome"]],
            "source_event_sha256": ranked["ranked_doc_ids"], "delivered_bytes": 0,
            "elapsed_ms": None, "timing_kind": "unknown",
        })
        delivery = integrate(
            sources.read_bytes(), ranked["ranked_doc_ids"], recipient=recipient,
            scope={"recipient_id": recipient, "allowed_authors": ["planning"]},
            as_of=cutoff, top_k=3, max_bytes=1024, route=ranked["outcome"],
        )
        assert delivery["outcome"] == "no_evidence"
        assert delivery["source_event_sha256"] == []
        assert delivery["budget"]["copy_bytes"] == 0
    _store(tmp_path / "runs.jsonl", runs, lines=True)

    def run(tool, *args):
        subprocess.run([sys.executable, "-B", str(tool), *args], cwd=tmp_path, check=True)

    run(PROVENANCE, "verdicts", "--manifest", "manifest.json", "--runs", "runs.jsonl",
        "--out", "provenance.jsonl")
    provenance = (tmp_path / "provenance.jsonl").read_bytes()
    checked = [json.loads(row) for row in provenance.splitlines()]
    expected_verdicts = {
        ("q1", refs["window"], "admissible"),
        ("q2", refs["reason"], "admissible"),
    }
    if with_denied_citations:
        expected_verdicts.update({("q1", refs["restricted"], "denied"), ("q1", refs["future"], "denied")})
    if mixed_ranking:
        expected_verdicts.update({("q1", refs["previous"], "stale"), ("q1", refs["reason"], "admissible")})
    assert {(row["case_id"], row["source_event_sha256"], row["verdict"]) for row in checked} == expected_verdicts
    manifest["provenance_sha256"] = hashlib.sha256(provenance).hexdigest()
    _store(manifest_path, manifest)
    run(REPLAY, "prepare", "--manifest", "manifest.json", "--runs", "runs.jsonl", "--out-dir", "prepared")
    blinded = [json.loads(row) for row in (tmp_path / "prepared/grading.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(blinded) == 3
    assert all(set(row) == {"trial_id", "question", "answer"} for row in blinded)
    assert len({row["trial_id"] for row in blinded}) == len(cases)
    grades = {"Noon.": True, "Sateen vuoksi.": False, None: None}
    _store(tmp_path / "grades.jsonl", [
        {"trial_id": row["trial_id"], "answer_atoms_ok": grades[row["answer"]]} for row in blinded
    ], lines=True)
    run(REPLAY, "score", "--manifest", "manifest.json", "--prepared", "prepared", "--labels", "labels.json",
        "--grades", "grades.jsonl", "--out", "scorecard.json")
    score = json.loads((tmp_path / "scorecard.json").read_text(encoding="utf-8"))
    direct = score["arms"]["direct"]
    assert score["delivery_budget"] == {"unit": "utf8_evidence_context_bytes", "max_bytes": 1024}
    assert direct["delivery_byte_basis_counts"] == {"verified": 3, "declared_only": 0, "no_record": 0}
    assert (direct["source_hit"], direct["source_denominator"]) == (2, 2)
    assert direct["wrong_but_cited"] == 1
    passing_answers = 0 if with_denied_citations else 1
    assert direct["inadmissible_citations"] == (2 if with_denied_citations else 0)
    assert (direct["strict_pass"], direct["strict_denominator"]) == (passing_answers, 2)
    assert (direct["negative_pass"], direct["negative_denominator"]) == (1, 1)
    languages = score["strata"]["language"]
    english = languages["en"]["arms"]["direct"]
    finnish = languages["fi"]["arms"]["direct"]
    assert (english["strict_pass"], english["strict_denominator"]) == (passing_answers, 1)
    assert (finnish["source_hit"], finnish["strict_pass"], finnish["strict_denominator"]) == (1, 0, 1)
    assert (finnish["negative_pass"], finnish["negative_denominator"]) == (1, 1)
    if mixed_ranking:
        ranked_case = languages["en"]["arms"]["mind"]
        assert ranked_case["outcomes"] == {"candidates": 1}
        assert (ranked_case["source_hit"], ranked_case["source_denominator"]) == (1, 1)
        assert ranked_case["source_precision_denominator"] == 3
        assert ranked_case["inadmissible_citations"] == 1
        assert ranked_case["strict_pass"] is None
        mixed = score["arms"]["mind"]
        assert (mixed["strict_eligible"], mixed["strict_graded"], mixed["strict_ungraded"]) == (2, 1, 1)
        assert mixed["strict_graded_pass"] == 0
        assert score["source_pairwise"]["direct_vs_mind"] == {
            "pairs": 2, "candidate_wins": 0, "direct_wins": 1, "ties": 1,
        }
        assert score["strict_pairwise_coverage"]["direct_vs_mind"] == {
            "eligible_pairs": 2, "graded_pairs": 1, "ungraded_pairs": 1,
            "candidate_wins": 0, "direct_wins": 0, "ties": 1,
        }
    for arm in (("combined",) if mixed_ranking else ("mind", "combined")):
        unmeasured = score["arms"][arm]
        assert unmeasured["status"] == "unmeasured"
        assert unmeasured["strict_pass"] is None
        assert unmeasured["strict_denominator"] is None
        assert score["pairwise"][f"direct_vs_{arm}"] is None


def test_ranked_reference_rechecked_in_each_recipient_scope():
    from collections import Counter

    from tools import wd_mind_bilingual_rank as ranker
    from tools import wd_mind_content_query_readonly as screen
    from tools.wd_mind_replay_handoff import integrate

    drill = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    rows = [row for row in drill["sources"] if row["ts_utc"] <= drill["cutoff_utc"]]
    prefix = b"".join(_encoded(row) + b"\n" for row in rows)
    synthetic_scores = {"window": 0.95, "reason": 0.60, "unrelated": 0.58}
    candidates = []
    frequencies = Counter()
    for row in rows:
        if row["agent"] != "planning":
            continue
        decision, encoded = screen._classify_with_policy(
            row["text"], screen.MAX_MESSAGE_CHARS, screen.IdentifierPolicy(("synthetic-blocked-id",))
        )
        assert decision == "KEEP"
        passage = screen.decode_text(encoded)
        terms = ranker.extract_bilingual_terms(passage)
        frequencies.update(terms["words"] | terms["glossary_en"])
        candidates.append({
            "doc_id": hashlib.sha256(_encoded(row)).hexdigest(),
            "text": passage,
            "score": synthetic_scores[row["key"]],
        })

    result = ranker.rank_bilingual_candidates(
        drill["cases"][0]["question"], candidates,
        config={"top_k": 1, "require_sha256_doc_id": True},
        corpus_term_df=dict(frequencies), corpus_doc_count=len(candidates),
    )
    assert result["outcome"] == "CANDIDATES"
    expected = hashlib.sha256(_encoded(next(row for row in rows if row["key"] == "window"))).hexdigest()
    assert result["ranked_doc_ids"] == [expected]

    for recipient, author, allowed in (
        ("planning-reader", "planning", True),
        ("workshop-reader", "workshop", False),
    ):
        copy = integrate(
            prefix, result["ranked_doc_ids"], recipient=recipient,
            scope={"recipient_id": recipient, "allowed_authors": [author]},
            as_of=drill["cutoff_utc"], top_k=3, max_bytes=1024, route=result["outcome"],
        )
        assert copy["source_event_sha256"] == ([expected] if allowed else [])
        assert copy["outcome"] == ("candidates" if allowed else "no_evidence")
        serialized = _encoded(copy).decode("utf-8")
        assert all(row["text"] not in serialized for row in rows)
        assert drill["cases"][0]["question"] not in serialized
        assert "allowed_authors" not in serialized

    unavailable = ranker.rank_bilingual_candidates(
        drill["cases"][0]["question"], [dict(candidate, score=None) for candidate in candidates]
    )
    assert unavailable["outcome"] == "UNMEASURED"
    copy = integrate(
        prefix, unavailable["ranked_doc_ids"], recipient="planning-reader",
        scope={"recipient_id": "planning-reader", "allowed_authors": ["planning"]},
        as_of=drill["cutoff_utc"], top_k=3, max_bytes=1024, route=unavailable["outcome"],
    )
    assert copy["outcome"] == "unmeasured"
    assert copy["source_event_sha256"] == []


def test_recorded_ranker_failures_and_abstention_keep_planned_denominators(tmp_path):
    from tools import wd_mind_bilingual_rank as ranker
    from tools import wd_mind_paired_replay as scorer
    from tools.wd_mind_replay_handoff import integrate

    outcome_map = _ranker_run_outcomes()
    assert set(outcome_map.values()) <= set(scorer.RUN_OUTCOMES)
    cases = {
        "absent-upstream": ([], "NO_ANSWER", "nonresponse"),
        "missing-score": ([{"doc_id": "a", "text": "harbour", "score": None}], "UNMEASURED", "unavailable"),
        "refused": ([{"doc_id": "a", "text": "harbour", "score": 2.0}], "REFUSED", "refused"),
        "abstained": ([{"doc_id": "a", "text": " ", "score": 0.1}], "ABSTAIN", "abstain"),
    }
    manifest = {"arms": {"mind": "expected"}, "top_k": 3, "max_bytes": 1024}
    replay = scorer.Replay(manifest, "", dict.fromkeys(cases), frozenset(), tmp_path)
    observed = {}
    for case_id, (candidates, rank_outcome, run_outcome) in cases.items():
        ranked = ranker.rank_bilingual_candidates("harbour", candidates)
        assert ranked["outcome"] == rank_outcome
        copy = integrate(
            b"", ranked["ranked_doc_ids"], route=ranked["outcome"], recipient="reader",
            scope={"recipient_id": "reader", "allowed_authors": ["planning"]},
            as_of="2026-01-10T12:00:00Z", top_k=3, max_bytes=1024,
        )
        run = {
            "case_id": case_id, "arm": "mind", "outcome": outcome_map[ranked["outcome"]],
            "answer": None, "source_event_sha256": ranked["ranked_doc_ids"],
            "delivered_bytes": 0, "elapsed_ms": None, "timing_kind": "unknown",
        }
        assert copy["source_event_sha256"] == []
        assert run["outcome"] == run_outcome
        observed[case_id, "mind"] = (case_id, run, scorer.validate_run(replay, run))

    for expected in ("answer", "abstain"):
        gold = ["f" * 64] if expected == "answer" else []
        labels = {key: {"expected": expected, "gold_source_ids": gold} for key in cases}
        rows = {key: scorer.evaluate(replay, key, "mind", observed, labels[key], {}) for key in cases}
        counts = scorer.summarize(rows, labels, list(cases), measured=True)
        assert counts["outcomes"] == {"nonresponse": 1, "unavailable": 1, "refused": 1, "abstain": 1}
        if expected == "answer":
            assert (counts["strict_pass"], counts["strict_denominator"]) == (0, 4)
            assert (counts["source_hit"], counts["source_denominator"]) == (0, 4)
        else:
            assert (counts["negative_pass"], counts["negative_denominator"]) == (1, 4)
