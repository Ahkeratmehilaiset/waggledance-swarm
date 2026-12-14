"""Score prerecorded Mind evidence offline with sealed arm labels.

Run this module with "prepare --manifest FILE --runs FILE --out-dir DIR", then
share only DIR/grading.jsonl with the grader. Keep DIR/index.json, the manifest,
and labels on the scoring side. Run "score --manifest FILE --prepared DIR
--labels FILE --grades FILE --out FILE" after grades are fixed.

Manifest v1 names a UTF-8 sources JSONL prefix (cursor in bytes and SHA-256),
a scope JSON file (recipient_id and allowed_authors), a provenance JSONL file,
their digests, the labels SHA-256 commitment, common top_k/max_bytes, arms
marked expected or unmeasured, and cases (case_id, set, split, language, need,
recipient_id, question). Source IDs hash individual JSONL rows without LF.
Provenance rows bind case/recipient/source IDs to the prefix/scope digests
and cutoff. Only admissible, in-prefix and in-scope citations count.

Run JSONL rows carry case_id, arm, outcome, answer (null unless answered),
ordered source_event_sha256, delivered_bytes, elapsed_ms and timing_kind.
The delivery budget counts exact UTF-8 bytes of the evidence context passed
to the common answer stage, including separators. Answer text has its own field.
To verify a count, include both delivered_context_file (relative to the
manifest directory) and delivered_context_sha256 for that exact payload.
Prepare and score check the digest and byte length without copying those bytes
into the grading or score output. Legacy counts without a witness remain
usable and appear as declared_only. Verification binds the supplied artifact;
the replay does not observe delivery to an answer stage.
Use synthetic fixtures in Git. These commands do not call a live reader or
retrieve answers. An optional private manifest blind_seed fixes or salts
trial IDs. The grader returns trial_id and answer_atoms_ok (boolean or null).

Score v1 includes source_pairwise for answerable cases across measured arms
and wrong_but_cited for wrong answers citing an admissible gold source.
The original strict totals and pairwise results are available on fully
graded cohorts. The strict_eligible, strict_graded, strict_ungraded and
strict_graded_pass counts expose partial results, and strict_pairwise_coverage
does the same for pairs. Explicit non-answer failures, including missing
runs on expected arms, are determinate strict failures. Candidate-only runs
and answers without grades are undetermined. Use the eligible denominator
with observed passes for a conservative rate across the planned cohort.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
import sys


SCHEMA = "wd.mind-paired-replay.v1"
LABEL_SCHEMA = "wd.mind-paired-replay-labels.v1"
SCORE_SCHEMA = "wd.mind-paired-replay-score.v1"
CORE_ARMS = ("direct", "mind", "combined")
RUN_OUTCOMES = ("answered", "candidates", "abstain", "refused", "timeout",
                "nonresponse", "unavailable")
_DIGEST = re.compile(r"[0-9a-f]{64}")


class ReplayError(ValueError):
    """Invalid or inconsistent replay evidence."""


def require(condition, reason):
    if not condition:
        raise ReplayError(reason)


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()


def unique_object(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result), "duplicate JSON key")
    return result


def invalid_constant(_):
    raise ReplayError("nonfinite JSON number")


def read_object(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
    require(isinstance(value, dict), "expected a JSON object")
    return value


def jsonl(raw):
    # Split on LF only so CR, if present, remains a byte of the source row.
    for line in raw.removesuffix(b"\n").split(b"\n") if raw else ():
        require(bool(line.strip()), "empty JSONL row")
        yield line, read_object(line)


def is_hash(value):
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def is_string(value):
    return isinstance(value, str) and bool(value.strip())


def utc(value):
    require(isinstance(value, str) and value.endswith("Z"), "expected UTC timestamp")
    return datetime.fromisoformat(value)


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def ids(value):
    require(isinstance(value, list) and all(is_hash(item) for item in value), "invalid source IDs")
    require(len(set(value)) == len(value), "repeated source ID")
    return value


def keyed(rows, key, reason):
    mapping = {}
    for row in rows:
        identity = key(row)
        require(identity not in mapping, reason)
        mapping[identity] = row
    return mapping


def pinned_file(root, name, digest):
    require(is_string(name) and is_hash(digest), "missing file or digest")
    relative = Path(name)
    path = (root / relative).resolve()
    require(not relative.is_absolute() and path.is_relative_to(root), "manifest path outside its directory")
    raw = path.read_bytes()
    require(sha256(raw) == digest, "manifest artifact digest mismatch")
    return raw


@dataclass(frozen=True)
class Replay:
    manifest: dict
    manifest_hash: str
    cases: dict
    eligible: frozenset
    root: Path


def load_replay(path):
    path = path.resolve()
    raw = path.read_bytes()
    manifest = read_object(raw)
    require(manifest.get("schema") == SCHEMA, "unsupported manifest schema")
    require(is_string(manifest.get("dataset_id")), "missing dataset ID")
    require(is_hash(manifest.get("label_sha256")), "missing label commitment")
    require(integer(manifest.get("top_k"), 1) and integer(manifest.get("max_bytes"), 1), "invalid budgets")
    cutoff = utc(manifest.get("as_of"))
    seed = manifest.get("blind_seed", "")
    require(isinstance(seed, str), "invalid blind seed")

    arms = manifest.get("arms")
    require(isinstance(arms, dict) and set(CORE_ARMS) <= arms.keys() <= {*CORE_ARMS, "fi_experiment"},
            "unexpected replay arms")
    require(arms["direct"] == "expected" and all(status in ("expected", "unmeasured") for status in arms.values()),
            "invalid arm declaration")

    rows = manifest.get("cases")
    require(isinstance(rows, list) and bool(rows), "manifest must have cases")
    for row in rows:
        require(isinstance(row, dict) and all(is_string(row.get(key)) for key in
                ("case_id", "set", "split", "language", "recipient_id", "question")), "invalid case")
        require(row.get("need") in ("state", "recall"), "invalid case need")
    cases = keyed(rows, lambda row: row["case_id"], "duplicate case")

    prefix = pinned_file(path.parent, manifest.get("source_file"), manifest.get("prefix_sha256"))
    require(integer(manifest.get("prefix_cursor_bytes")) and manifest["prefix_cursor_bytes"] == len(prefix),
            "prefix cursor mismatch")
    policy = read_object(pinned_file(path.parent, manifest.get("scope_file"), manifest.get("scope_sha256")))
    authors = policy.get("allowed_authors")
    require(is_string(policy.get("recipient_id")) and isinstance(authors, list) and all(map(is_string, authors)),
            "invalid scope policy")
    require(all(row["recipient_id"] == policy["recipient_id"] for row in rows), "case outside supplied scope")

    visible = set()
    for line, row in jsonl(prefix):
        require(is_string(row.get("agent")), "source missing author")
        if utc(row.get("ts_utc")) <= cutoff and row["agent"] in authors:
            visible.add(sha256(line))

    raw_verdicts = pinned_file(path.parent, manifest.get("provenance_file"), manifest.get("provenance_sha256"))
    verdicts = keyed((row for _, row in jsonl(raw_verdicts)),
                     lambda row: (row["case_id"], row["recipient_id"], row["source_event_sha256"]),
                     "duplicate provenance verdict")
    eligible = set()
    for (case_id, recipient, source_id), verdict in verdicts.items():
        require(case_id in cases and recipient == cases[case_id]["recipient_id"] and is_hash(source_id),
                "provenance identity mismatch")
        require(verdict.get("prefix_sha256") == manifest["prefix_sha256"]
                and verdict.get("scope_sha256") == manifest["scope_sha256"]
                and utc(verdict.get("as_of")) == cutoff, "provenance snapshot mismatch")
        status = verdict.get("verdict")
        require(status in ("admissible", "stale", "denied", "unknown"), "invalid provenance verdict")
        if status == "admissible" and source_id in visible:
            eligible.add((case_id, source_id))
    return Replay(manifest, sha256(raw), cases, frozenset(eligible), path.parent)


def delivery_basis(replay, run):
    if "delivered_context_file" not in run and "delivered_context_sha256" not in run:
        return "declared_only"
    payload = pinned_file(replay.root, run.get("delivered_context_file"), run.get("delivered_context_sha256"))
    require(len(payload) == run["delivered_bytes"], "delivery byte count does not match UTF-8 evidence")
    try:
        payload.decode("utf-8")
    except UnicodeDecodeError:
        raise ReplayError("delivery evidence is not valid UTF-8") from None
    return "verified"


def validate_run(replay, run):
    manifest = replay.manifest
    require(isinstance(run, dict), "invalid run")
    require(run.get("case_id") in replay.cases and manifest["arms"].get(run.get("arm")) == "expected",
            "run for unknown case or unmeasured arm")
    outcome = run.get("outcome")
    require(outcome in RUN_OUTCOMES, "invalid run outcome")
    sources = ids(run.get("source_event_sha256"))
    require(len(sources) <= manifest["top_k"], "run exceeds citation cap")
    cost = run.get("delivered_bytes")
    require(integer(cost) and cost <= manifest["max_bytes"], "run exceeds byte budget")
    answer = run.get("answer")
    require(is_string(answer) if outcome == "answered" else answer is None, "invalid answer for outcome")
    if outcome == "candidates":
        require(bool(sources), "candidate outcome missing citations")
    elif outcome != "answered":
        require(not sources, "citations on a non-answer outcome")
    timing_kind, elapsed = run.get("timing_kind"), run.get("elapsed_ms")
    require(timing_kind in ("measured", "replayed", "unknown"), "invalid timing kind")
    if elapsed is None:
        require(timing_kind == "unknown", "missing elapsed time")
    else:
        require(timing_kind != "unknown" and type(elapsed) in (int, float)
                and math.isfinite(elapsed) and elapsed >= 0, "invalid elapsed time")
    return delivery_basis(replay, run)


def trial_id(replay, run):
    return sha256(json_bytes([replay.manifest_hash, replay.manifest.get("blind_seed", ""), run]))


def prepare(manifest, runs, out_dir):
    replay = load_replay(manifest)
    raw = runs.read_bytes()
    observed = keyed((row for _, row in jsonl(raw)), lambda row: (row["case_id"], row["arm"]),
                     "duplicate case/arm run")
    entries = []
    for run in observed.values():
        validate_run(replay, run)
        entries.append({"trial_id": trial_id(replay, run), "run": run})
    entries.sort(key=lambda entry: entry["trial_id"])

    grading = []
    for entry in entries:
        run = entry["run"]
        if run["outcome"] in ("answered", "abstain"):
            grading.append({"trial_id": entry["trial_id"], "question": replay.cases[run["case_id"]]["question"],
                            "answer": run.get("answer")})

    out_dir.mkdir(parents=True, exist_ok=True)
    index = {"manifest_sha256": replay.manifest_hash, "runs_sha256": sha256(raw), "trial_index": entries}
    (out_dir / "index.json").write_bytes(json_bytes(index))
    (out_dir / "grading.jsonl").write_bytes(b"".join(map(json_bytes, grading)))


def load_grades_and_labels(replay, prepared, labels_path, grades_path):
    labels_raw = labels_path.read_bytes()
    require(sha256(labels_raw) == replay.manifest["label_sha256"], "label commitment mismatch")
    document = read_object(labels_raw)
    require(document.get("schema") == LABEL_SCHEMA and isinstance(document.get("cases"), list),
            "invalid labels")
    labels = keyed(document["cases"], lambda label: label["case_id"], "duplicate case label")
    require(labels.keys() == replay.cases.keys(), "labels do not cover manifest cases")
    for label in labels.values():
        expected = label.get("expected")
        gold = ids(label.get("gold_source_ids"))
        require((expected == "answer" and gold) or (expected == "abstain" and not gold), "invalid case label")

    index = read_object((prepared / "index.json").read_bytes())
    require(index.get("manifest_sha256") == replay.manifest_hash and is_hash(index.get("runs_sha256")),
            "prepared index manifest mismatch")
    require(isinstance(index.get("trial_index"), list), "invalid prepared index")
    entries = keyed(index["trial_index"], lambda row: row["trial_id"], "duplicate trial")
    observed = {}
    for identity, entry in entries.items():
        run = entry["run"]
        basis = validate_run(replay, run)
        require(identity == trial_id(replay, run), "trial ID does not bind to manifest and run key")
        key = (run["case_id"], run["arm"])
        require(key not in observed, "duplicate prepared case/arm")
        observed[key] = (identity, run, basis)

    grades = keyed((row for _, row in jsonl(grades_path.read_bytes())), lambda grade: grade["trial_id"],
                   "duplicate trial grade")
    for identity, grade in grades.items():
        require(set(grade) == {"trial_id", "answer_atoms_ok"} and identity in entries, "grade outside trial index")
        atoms = grade["answer_atoms_ok"]
        outcome = entries[identity]["run"]["outcome"]
        require((outcome == "answered" and type(atoms) is bool) or (outcome == "abstain" and atoms is None),
                "grade does not match trial outcome")
    return observed, labels, grades


def evaluate(replay, case_id, arm, observed, label, grades):
    if replay.manifest["arms"][arm] == "unmeasured":
        return {"outcome": "unmeasured", "strict": None, "source_hit": None, "wrong_but_cited": None,
                "relevant": 0, "citations": 0, "invalid": 0, "elapsed": None, "delivery_basis": "no_record"}

    identity, run, basis = observed.get((case_id, arm), (None, {"outcome": "nonresponse"}, "no_record"))
    refs = run.get("source_event_sha256", [])
    valid = {source for source in refs if (case_id, source) in replay.eligible}
    relevant = len(valid.intersection(label["gold_source_ids"]))
    hit = relevant > 0
    invalid = len(refs) - len(valid)
    outcome = run["outcome"]
    atom_grade = grades.get(identity, {}).get("answer_atoms_ok")
    strict = False
    if outcome == "candidates" or (outcome == "answered" and atom_grade is None):
        strict = None
    elif outcome == "answered":
        strict = hit and atom_grade and invalid == 0
    return {"outcome": outcome, "strict": strict, "source_hit": hit, "relevant": relevant,
            "wrong_but_cited": outcome == "answered" and atom_grade is False and hit,
            "citations": len(refs), "invalid": invalid, "delivery_basis": basis,
            "elapsed": run.get("elapsed_ms") if run.get("timing_kind") == "measured" else None}


def summarize(arm_rows, labels, case_ids, measured):
    positives = [arm_rows[key] for key in case_ids if labels[key]["expected"] == "answer"]
    negatives = [arm_rows[key] for key in case_ids if labels[key]["expected"] == "abstain"]
    rows = positives + negatives
    outcomes = dict(Counter(row["outcome"] for row in rows))
    strict_graded = [row["strict"] for row in positives if row["strict"] is not None]
    strict_ungraded = len(positives) - len(strict_graded)
    strict_known = measured and strict_ungraded == 0
    elapsed = sorted(row["elapsed"] for row in rows if row["elapsed"] is not None)
    citations = sum(row["citations"] for row in rows)
    evidence_counts = Counter(row["delivery_basis"] for row in rows)
    # Nearest rank percentiles on measured rows only.
    return {
        "status": "observed" if measured else "unmeasured",
        "run_state": "EXPECTED" if measured else "NOT_RUN",
        "planned_answerable": len(positives),
        "planned_negative": len(negatives),
        "outcomes": outcomes,
        "delivery_byte_basis_counts": {
            basis: evidence_counts[basis] for basis in ("verified", "declared_only", "no_record")
        },
        "strict_pass": sum(strict_graded) if strict_known else None,
        "strict_denominator": len(positives) if strict_known else None,
        "strict_eligible": len(positives) if measured else None,
        "strict_graded": len(strict_graded) if measured else None,
        "strict_ungraded": strict_ungraded if measured else None,
        "strict_graded_pass": sum(strict_graded) if measured else None,
        "wrong_but_cited": sum(row["wrong_but_cited"] for row in positives) if measured else None,
        "source_hit": sum(row["source_hit"] for row in positives) if measured else None,
        "source_denominator": len(positives) if measured else None,
        "source_precision_numerator": sum(row["relevant"] for row in rows) if measured else None,
        "source_precision_denominator": citations if measured else None,
        "inadmissible_citations": sum(row["invalid"] for row in rows) if measured else None,
        "negative_pass": sum(row["outcome"] == "abstain" for row in negatives) if measured else None,
        "negative_denominator": len(negatives) if measured else None,
        "negative_false_answers": sum(row["outcome"] == "answered" for row in negatives) if measured else None,
        "negative_candidates": sum(row["outcome"] == "candidates" for row in negatives) if measured else None,
        "timed_runs": len(elapsed),
        "p50_ms": elapsed[math.ceil(0.50 * len(elapsed)) - 1] if elapsed else None,
        "p95_ms": elapsed[math.ceil(0.95 * len(elapsed)) - 1] if elapsed else None,
    }


def complete_pair_counts(coverage):
    if coverage is None or not coverage["graded_pairs"] or coverage["ungraded_pairs"]:
        return None
    return {"pairs": coverage["graded_pairs"], "candidate_wins": coverage["candidate_wins"],
            "direct_wins": coverage["direct_wins"], "ties": coverage["ties"]}


def paired(direct, other, labels, case_ids, *, metric="strict", include_coverage=False):
    pairs = [(direct[key][metric], other[key][metric]) for key in case_ids
             if labels[key]["expected"] == "answer"]
    graded = [pair for pair in pairs if None not in pair]
    wins = graded.count((False, True))
    losses = graded.count((True, False))
    coverage = {
        "eligible_pairs": len(pairs), "graded_pairs": len(graded), "ungraded_pairs": len(pairs) - len(graded),
        "candidate_wins": wins, "direct_wins": losses, "ties": len(graded) - wins - losses,
    }
    return coverage if include_coverage else complete_pair_counts(coverage)


def score(manifest, prepared, labels_path, grades_path, out):
    replay = load_replay(manifest)
    observed, labels, grades = load_grades_and_labels(replay, prepared, labels_path, grades_path)
    arms = replay.manifest["arms"]
    evaluations = {
        arm: {key: evaluate(replay, key, arm, observed, labels[key], grades) for key in replay.cases}
        for arm in arms
    }

    def cohort(case_ids):
        strict_coverage, source_pairwise = {}, {}
        for arm, rows in evaluations.items():
            if arm == "direct":
                continue
            comparison = f"direct_vs_{arm}"
            strict_coverage[comparison] = source_pairwise[comparison] = None
            if arms[arm] == "expected":
                strict_coverage[comparison] = paired(evaluations["direct"], rows, labels, case_ids,
                                                     include_coverage=True)
                source_pairwise[comparison] = paired(evaluations["direct"], rows, labels, case_ids,
                                                      metric="source_hit")
        return {
            "arms": {arm: summarize(rows, labels, case_ids, arms[arm] == "expected")
                     for arm, rows in evaluations.items()},
            "pairwise": {name: complete_pair_counts(coverage) for name, coverage in strict_coverage.items()},
            "source_pairwise": source_pairwise,
            "strict_pairwise_coverage": strict_coverage,
        }

    strata = {}
    for field in ("set", "split", "language", "need"):
        buckets = {}
        for key, case in replay.cases.items():
            buckets.setdefault(case[field], []).append(key)
        strata[field] = {bucket: cohort(case_ids) for bucket, case_ids in buckets.items()}

    result = {
        "schema": SCORE_SCHEMA, "dataset_id": replay.manifest["dataset_id"], "authority": "none",
        "manifest_sha256": replay.manifest_hash,
        "delivery_budget": {"unit": "utf8_evidence_context_bytes", "max_bytes": replay.manifest["max_bytes"]},
        **cohort(list(replay.cases)), "strata": strata,
    }
    out.write_bytes(json_bytes(result))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare", help="create blind grades input and a scoring-side index")
    score_parser = commands.add_parser("score", help="verify the frozen labels and write aggregate scores")
    for subparser, options in ((prepare_parser, ("manifest", "runs", "out-dir")),
                               (score_parser, ("manifest", "prepared", "labels", "grades", "out"))):
        for option in options:
            subparser.add_argument(f"--{option}", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            prepare(args.manifest, args.runs, args.out_dir)
        else:
            score(args.manifest, args.prepared, args.labels, args.grades, args.out)
    except ReplayError as exc:
        print(f"Replay refused: {exc}", file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        # Paths, questions, answers and labels may be private.
        print("Replay refused: invalid or unavailable local input/output", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
