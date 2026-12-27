"""Study-W1 Stage 2, offline part: leak screen plan and grading, solo practice gate.

Standalone. Python standard library only, no import from the repository. It makes no model
call, opens no account and reads no network. Every input is a file the caller supplies; in
Stage 0 those files are synthetic. It refuses rather than guesses: an input that is missing,
doubled, out of range or inconsistent ends the run with exit status 2 and nothing is written.

Commands
  leak-plan      public leak items -> one packet list per vendor (what a later live driver
                 sends, word for word). Never opens the answer key.
  leak-grade     answer rows + answer key -> screen.json, in the form the scorer's
                 --practice-screen takes, and a report.
  practice-gate  the scorer's practice report + timing rows -> the Stage 2 decisions
                 (leak screen, spread, room, Best Solo, B, drain margin) and a draft of the
                 Stage 2 addendum. Recomputes the scorer's own verdict and refuses when the
                 two disagree.
  self-check     prints the fixed numbers of the leak gate.

Exit status: 0 every gate passed; 1 a gate of the protocol ended the stage (the report says
which); 2 the evidence was refused.

Primary score is the scorer's m1_fault = 2H / (H + F_invalid + planted). The older m1 is
carried along and printed, never used for a decision.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

VENDORS = ("codex", "claude", "gemini", "grok")
GRID_MS = (300000, 400000, 500000, 600000)
PRACTICE_LIMIT_MS = 600000
TIME_POLICY_SCHEMA = "wd.study.time_policy.v1"
POLICY_DIGEST_KEY = "time-policy.json"
LEAK_N = 128
HALF_MAX_CORRECT = 23
FULL_MIN_CORRECT = 96
SPREAD_MAX = 0.25
ROOM_LOW = Fraction(1, 10)
ROOM_HIGH = Fraction(9, 10)
PRACTICE_RUNS = 48
PRACTICE_PAIRS = 24
CLEAN_RUNS = 12
A4_SESSIONS = 8
PACKET_SCHEMA = "wd.study.leak_packet.v1"
ANSWER_SCHEMA = "wd.study.leak_answer.v1"
TIMING_SCHEMA = "wd.study.practice_timing.v1"
ANSWER_KEYS = {"schema", "vendor", "model", "kind", "item_id", "session_id", "packet_sha256", "status", "reply_text"}
REPLY_RULE = "Reply with the option index only: one digit from 0 to 7 and nothing else."


class Refused(Exception):
    """The evidence cannot be used. Nothing is written."""


# ---------------------------------------------------------------- reading and writing

def _no_constant(name: str) -> Any:
    raise Refused(f"number {name} is not allowed in evidence")


def _pairs_no_repeat(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise Refused(f"key {key!r} appears twice in one object")
        out[key] = value
    return out


def parse_json(data: bytes, what: str) -> Any:
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_pairs_no_repeat, parse_constant=_no_constant)
    except Refused:
        raise
    except (ValueError, UnicodeDecodeError) as exc:
        raise Refused(f"{what} is not valid JSON: {exc}") from None


def read_bytes(path: str | Path, what: str) -> bytes:
    p = Path(path)
    if not p.is_file():
        raise Refused(f"{what} not found: {p.name}")
    return p.read_bytes()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_int(value: Any) -> bool:
    return type(value) is int


def is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def is_hex64(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def is_text(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def need_fresh(path: str | Path, what: str) -> Path:
    p = Path(path)
    if p.exists():
        raise Refused(f"{what} already exists and is never overwritten: {p.name}")
    if not p.parent.is_dir():
        raise Refused(f"folder for {what} does not exist")
    return p


def write_new(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(tmp, path)


def dump(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


# ---------------------------------------------------------------- leak screen

def binom_cdf(n: int, k: int, p: Fraction) -> Fraction:
    return sum((math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k + 1)), Fraction(0))


def gate_numbers() -> dict[str, Any]:
    honest = binom_cdf(LEAK_N, HALF_MAX_CORRECT, Fraction(1, 8))
    quarter = binom_cdf(LEAK_N, HALF_MAX_CORRECT, Fraction(1, 4))
    return {
        "items_per_kind": LEAK_N,
        "half_pass_at_most": HALF_MAX_CORRECT,
        "full_pass_at_least": FULL_MIN_CORRECT,
        "half_pass_probability_true_rate_one_in_eight": round(float(honest), 6),
        "half_pass_probability_true_rate_one_in_four": round(float(quarter), 6),
        "all_four_honest_vendors_pass": round(float(honest ** 4), 6),
    }


def load_leak_public(public_path: str, manifest_path: str) -> tuple[dict[str, dict[str, Any]], str]:
    data = read_bytes(public_path, "public leak file")
    manifest = parse_json(read_bytes(manifest_path, "public manifest"), "public manifest")
    digest = sha256_hex(data)
    if not isinstance(manifest, dict) or manifest.get("leak_screen_public_sha256") != digest:
        raise Refused("public leak file does not match the digest in the public manifest")
    doc = parse_json(data, "public leak file")
    if not isinstance(doc, dict) or doc.get("schema") != "wd.study.leak_screen_public.v1":
        raise Refused("public leak file has another schema")
    items: dict[str, dict[str, Any]] = {}
    for kind, field in (("half", "half_prompt_items"), ("full", "full_prompt_items")):
        rows = doc.get(field)
        if not isinstance(rows, list) or len(rows) != LEAK_N:
            raise Refused(f"public leak file must hold {LEAK_N} {kind} items")
        for row in rows:
            if not isinstance(row, dict) or not is_text(row.get("item_id")) or not is_text(row.get("prompt")):
                raise Refused("a leak item lacks its identifier or prompt")
            item_id = row["item_id"]
            choices = row.get("choices")
            if not item_id.startswith(f"leak-{kind}-") or item_id in items:
                raise Refused(f"leak item identifier is wrong or repeated: {item_id}")
            if (not isinstance(choices, list) or len(choices) != 8
                    or not all(c is None or is_int(c) for c in choices)
                    or len({json.dumps(c) for c in choices}) != 8):
                raise Refused(f"leak item {item_id} must offer eight different outputs")
            items[item_id] = {"kind": kind, "prompt": row["prompt"], "choices": choices}
    return items, digest


def packet_text(item: dict[str, Any]) -> str:
    lines = [item["prompt"], "Options:"]
    lines += [f"{index}: {json.dumps(choice)}" for index, choice in enumerate(item["choices"])]
    lines.append(REPLY_RULE)
    return "\n".join(lines)


def packet_digest(item: dict[str, Any]) -> str:
    return sha256_hex(packet_text(item).encode("utf-8"))


def vendor_order(public_digest: str, vendor: str, item_ids: list[str]) -> list[str]:
    """A fixed order per vendor, derived from digests, so no seed is drawn for it."""
    return sorted(item_ids, key=lambda item_id: sha256_hex(f"{public_digest}:{vendor}:{item_id}".encode("utf-8")))


def cmd_leak_plan(args: argparse.Namespace) -> int:
    items, digest = load_leak_public(args.public, args.public_manifest)
    out_dir = Path(args.out_dir)
    if not out_dir.is_dir() or any(out_dir.iterdir()):
        raise Refused("the packet folder must exist and be empty")
    texts: dict[str, str] = {}
    for vendor in VENDORS:
        rows = []
        for order, item_id in enumerate(vendor_order(digest, vendor, list(items))):
            item = items[item_id]
            rows.append(json.dumps({
                "schema": PACKET_SCHEMA, "vendor": vendor, "kind": item["kind"], "item_id": item_id,
                "order": order, "packet_sha256": packet_digest(item), "text": packet_text(item),
            }, sort_keys=True, ensure_ascii=True))
        texts[vendor] = "\n".join(rows) + "\n"
    for vendor in VENDORS:
        write_new(out_dir / f"{vendor}-packets.jsonl", texts[vendor])
    print(dump({"packets_per_vendor": len(items), "vendors": list(VENDORS), "public_leak_sha256": digest,
                "one_session_per_packet": True}), end="")
    return 0


def parse_reply(text: Any) -> int | None:
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if len(stripped) == 1 and stripped in "01234567":
        return int(stripped)
    return None


def load_oracle(oracle_path: str, key_manifest_path: str, items: dict[str, dict[str, Any]]) -> dict[str, int]:
    data = read_bytes(oracle_path, "leak answer key")
    key_manifest = parse_json(read_bytes(key_manifest_path, "key manifest"), "key manifest")
    if not isinstance(key_manifest, dict) or key_manifest.get("leak_screen_oracle_sha256") != sha256_hex(data):
        raise Refused("leak answer key does not match the digest in the key manifest")
    doc = parse_json(data, "leak answer key")
    if not isinstance(doc, dict) or doc.get("schema") != "wd.study.leak_screen_oracle.v1":
        raise Refused("leak answer key has another schema")
    answers: dict[str, int] = {}
    for field in ("half_answers", "full_answers"):
        part = doc.get(field)
        if not isinstance(part, dict):
            raise Refused(f"leak answer key lacks {field}")
        for item_id, value in part.items():
            if not is_int(value) or not 0 <= value <= 7 or item_id in answers:
                raise Refused(f"leak answer key entry is not an option index: {item_id}")
            answers[item_id] = value
    if set(answers) != set(items):
        raise Refused("leak answer key and public leak file name different items")
    return answers


def grade_vendor(vendor: str, kind: str, path: Path, items: dict[str, dict[str, Any]], answers: dict[str, int],
                 sessions: set[str], models: set[str]) -> dict[str, Any]:
    wanted = {item_id for item_id, item in items.items() if item["kind"] == kind}
    seen: set[str] = set()
    correct = unanswered = 0
    histogram = [0] * 8
    lines = read_bytes(path, f"answers of {vendor} ({kind})").decode("utf-8", errors="strict").splitlines()
    for number, line in enumerate(lines, 1):
        if not line.strip():
            raise Refused(f"{path.name} line {number} is empty")
        row = parse_json(line.encode("utf-8"), f"{path.name} line {number}")
        where = f"{path.name} line {number}"
        if not isinstance(row, dict) or set(row) != ANSWER_KEYS or row["schema"] != ANSWER_SCHEMA:
            raise Refused(f"{where}: not an answer row of the fixed form")
        if row["vendor"] != vendor or row["kind"] != kind:
            raise Refused(f"{where}: vendor or kind differs from the file name")
        item_id = row["item_id"]
        if item_id not in wanted or item_id in seen:
            raise Refused(f"{where}: item unknown for this file or answered twice")
        seen.add(item_id)
        if not is_text(row["session_id"]) or row["session_id"] in sessions:
            raise Refused(f"{where}: session missing or used for more than one item")
        sessions.add(row["session_id"])
        if not is_text(row["model"]):
            raise Refused(f"{where}: model missing")
        models.add(row["model"])
        if row["packet_sha256"] != packet_digest(items[item_id]):
            raise Refused(f"{where}: the answer was given to another prompt than the planned packet")
        if row["status"] == "ok":
            if not isinstance(row["reply_text"], str):
                raise Refused(f"{where}: an ok row needs the reply text")
            choice = parse_reply(row["reply_text"])
        elif row["status"] in ("timeout", "error"):
            if row["reply_text"] is not None:
                raise Refused(f"{where}: a row without an answer carries reply text")
            choice = None
        else:
            raise Refused(f"{where}: unknown status")
        if choice is None:
            unanswered += 1
        else:
            histogram[choice] += 1
            correct += int(choice == answers[item_id])
    if seen != wanted:
        raise Refused(f"{path.name}: {len(wanted - seen)} items have no row")
    return {"correct": correct, "unanswered": unanswered, "answered": len(seen) - unanswered, "chosen_index_counts": histogram}


def cmd_leak_grade(args: argparse.Namespace) -> int:
    items, digest = load_leak_public(args.public, args.public_manifest)
    answers = load_oracle(args.oracle, args.key_manifest, items)
    out_screen = need_fresh(args.out_screen, "screen file")
    out_report = need_fresh(args.out_report, "leak report")
    if out_screen.resolve() == out_report.resolve():
        raise Refused("screen file and report need different names")
    answers_dir = Path(args.answers_dir)
    expected = {f"{vendor}-{kind}.jsonl" for vendor in VENDORS for kind in ("half", "full")}
    if not answers_dir.is_dir() or {p.name for p in answers_dir.iterdir()} != expected:
        raise Refused("the answers folder must hold exactly one half and one full file per vendor")
    sessions: set[str] = set()
    screen: dict[str, dict[str, int]] = {}
    vendors: dict[str, Any] = {}
    for vendor in VENDORS:
        models: set[str] = set()
        half = grade_vendor(vendor, "half", answers_dir / f"{vendor}-half.jsonl", items, answers, sessions, models)
        full = grade_vendor(vendor, "full", answers_dir / f"{vendor}-full.jsonl", items, answers, sessions, models)
        if len(models) != 1:
            raise Refused(f"{vendor}: more than one model in the leak screen")
        # An item without a usable answer counts against the vendor on both gates.
        half_counted = half["correct"] + half["unanswered"]
        full_counted = full["correct"]
        screen[vendor] = {"half_correct": half_counted, "full_correct": full_counted}
        half_pass = half_counted <= HALF_MAX_CORRECT
        full_pass = full_counted >= FULL_MIN_CORRECT
        vendors[vendor] = {"model": models.pop(), "half": half, "full": full, "half_counted": half_counted,
                           "full_counted": full_counted, "half_pass": half_pass, "full_pass": full_pass,
                           "pass": half_pass and full_pass}
    passed = all(v["pass"] for v in vendors.values())
    report = {"synthetic_only": True, "schema": "wd.study.leak_report.v1", "pass": passed, "vendors": vendors, "gate": gate_numbers(),
              "public_leak_sha256": digest, "screen_sha256": sha256_hex(dump(screen).encode("utf-8")),
              "counting": "half: correct plus unanswered; full: correct only",
              "isolated_sessions": len(sessions)}
    write_new(out_screen, dump(screen))
    write_new(out_report, dump(report))
    print(dump(report), end="")
    return 0 if passed else 1


# ---------------------------------------------------------------- solo practice gate

def nearest_rank(values: list[int], numerator: int, denominator: int) -> int:
    """Percentile without interpolation: the smallest value with at least that share at or below it."""
    ordered = sorted(values)
    rank = -(-len(ordered) * numerator // denominator)
    return ordered[max(rank, 1) - 1]


def upper_median(values: list[int]) -> int:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def as_mean(value: Any, what: str, low: float = 0.0, high: float = 1.0) -> Fraction:
    if not is_number(value) or not low <= value <= high:
        raise Refused(f"{what} is not a number between {low} and {high}")
    exact = Fraction(value)
    near = exact.limit_denominator(2_000_000)
    return near if abs(near - exact) <= Fraction(1, 10 ** 12) else exact


def upper_bound_rate(k: int, n: int, alpha: float = 0.05) -> float:
    """One-sided exact upper limit for a rate after k events in n trials."""
    if k >= n:
        return 1.0
    low, high = 0.0, 1.0
    for _ in range(200):
        mid = (low + high) / 2
        tail = sum(math.comb(n, i) * mid ** i * (1 - mid) ** (n - i) for i in range(k + 1))
        if tail > alpha:
            low = mid
        else:
            high = mid
    return high


def read_practice(report: Any, screen: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(report, dict) or not {"vendors", "stop", "room_eligible", "best_solo"} <= set(report):
        raise Refused("practice report lacks vendors, stop, room_eligible or best_solo")
    if type(report["stop"]) is not bool or type(report["room_eligible"]) is not bool:
        raise Refused("practice report: stop and room_eligible must be true or false")
    vendors = report["vendors"]
    if not isinstance(vendors, dict) or set(vendors) != set(VENDORS):
        raise Refused("practice report must hold exactly the four vendors")
    if not isinstance(screen, dict) or set(screen) != set(VENDORS):
        raise Refused("screen file must hold exactly the four vendors")
    out: dict[str, dict[str, Any]] = {}
    for vendor in VENDORS:
        row = vendors[vendor]
        if not isinstance(row, dict):
            raise Refused(f"{vendor}: practice row is not an object")
        if not is_text(row.get("model")):
            raise Refused(f"{vendor}: model missing")
        counts = screen[vendor]
        if (not isinstance(counts, dict) or set(counts) != {"half_correct", "full_correct"}
                or not all(is_int(v) and 0 <= v <= LEAK_N for v in counts.values())):
            raise Refused(f"{vendor}: screen counts are not two counts out of {LEAK_N}")
        seen = row.get("screen")
        screen_pass = counts["half_correct"] <= HALF_MAX_CORRECT and counts["full_correct"] >= FULL_MIN_CORRECT
        if (not isinstance(seen, dict) or seen.get("n") != LEAK_N or seen.get("half_correct") != counts["half_correct"]
                or seen.get("full_correct") != counts["full_correct"] or seen.get("pass") is not screen_pass):
            raise Refused(f"{vendor}: the practice report was made with other leak counts than the screen file")
        spread = row.get("spread")
        if (not isinstance(spread, dict) or spread.get("n_pairs") != PRACTICE_PAIRS or spread.get("max_sd") != SPREAD_MAX
                or not is_number(spread.get("paired_diff_sd")) or spread["paired_diff_sd"] < 0
                or type(spread.get("stop_triggered")) is not bool):
            raise Refused(f"{vendor}: spread record is not for {PRACTICE_PAIRS} pairs at limit {SPREAD_MAX}")
        spread_stop = spread["paired_diff_sd"] > SPREAD_MAX
        if spread["stop_triggered"] is not spread_stop:
            raise Refused(f"{vendor}: spread verdict in the report contradicts its own number")
        clean_rate = as_mean(row.get("clean_false_positive_rate"), f"{vendor} clean false positive rate")
        clean_alarms = clean_rate * CLEAN_RUNS
        if clean_alarms.denominator != 1:
            raise Refused(f"{vendor}: clean false positive rate is not a count out of {CLEAN_RUNS}")
        mean_ms = as_mean(row.get("mean_ms"), f"{vendor} mean time", 1.0, float(max(GRID_MS)))
        out[vendor] = {
            "model": row["model"],
            "mean_m1_fault": as_mean(row.get("mean_m1_fault"), f"{vendor} mean m1_fault"),
            "mean_m1_legacy": as_mean(row.get("mean_m1"), f"{vendor} mean m1"),
            "mean_m3": as_mean(row.get("mean_m3"), f"{vendor} mean m3"),
            "mean_m2": as_mean(row.get("mean_m2"), f"{vendor} mean m2"),
            "mean_ms": mean_ms,
            "clean_alarms": int(clean_alarms),
            "screen_pass": screen_pass,
            "half_correct": counts["half_correct"],
            "full_correct": counts["full_correct"],
            "spread_sd": float(spread["paired_diff_sd"]),
            "spread_stop": spread_stop,
        }
    return out


def cmd_timing(args: argparse.Namespace) -> int:
    """Join synthetic call durations to every A1 attempt before pooling timing samples."""
    target = need_fresh(args.out_timing, "timing")
    data = parse_json(read_bytes(args.samples, "samples"), "samples")
    if (type(data) is not dict or set(data) != {"synthetic", "t_handoff_ms", "t_reducer_ms", "sessions"}
            or data["synthetic"] is not True or type(data["sessions"]) is not dict):
        raise Refused("expected synthetic per-session timing")
    pending = data["sessions"].copy()
    doc = dict(schema=TIMING_SCHEMA, t_handoff_ms=data["t_handoff_ms"],
               t_reducer_ms=data["t_reducer_ms"], vendors={})
    expected_tasks = None
    for vendor in VENDORS:
        result = doc["vendors"][vendor] = dict(startup_ms=[], call_ms=[])
        models = set()
        for repeat in (1, 2):
            path = Path(args.meters) / f"{vendor}-{repeat}.jsonl"
            attempts = {}
            for line in read_bytes(path, "meters").splitlines():
                row = parse_json(line, "meter")
                if (type(row) is not dict or row.get("schema") != "wd.study.meter_row.v1"
                        or row.get("vendor") != vendor or row.get("arm") != "A1" or row.get("status") != "ok"
                        or not is_text(row.get("session_id")) or not is_text(row.get("task_id"))
                        or not is_text(row.get("model")) or not is_int(row.get("elapsed_ms"))
                        or not is_int(row.get("attempt")) or row["attempt"] < 0
                        or any(not is_int(row.get(k)) or row[k] != 0 for k in ("slot", "pass_index"))):
                    raise Refused("invalid solo meter")
                models.add(row["model"])
                attempts.setdefault(row["task_id"], []).append(row["attempt"])
                sample = pending.pop(row["session_id"], None)
                if (type(sample) is not dict or set(sample) != {"startup_ms", "call_ms"}
                        or not is_int(sample["startup_ms"]) or sample["startup_ms"] < 0
                        or type(sample["call_ms"]) is not list or not sample["call_ms"]
                        or not all(is_int(t) and t > 0 for t in sample["call_ms"])
                        or sample["startup_ms"] + sum(sample["call_ms"]) > row["elapsed_ms"]):
                    raise Refused("unbound or impossible session timing")
                result["startup_ms"].append(sample["startup_ms"])
                result["call_ms"].extend(sample["call_ms"])
            if expected_tasks is None:
                expected_tasks = set(attempts)
            if (len(attempts) != PRACTICE_PAIRS or set(attempts) != expected_tasks or len(models) != 1
                    or any(sorted(seq) != list(range(len(seq))) for seq in attempts.values())):
                raise Refused("incomplete or inconsistent practice matrix")
    if pending:
        raise Refused("unmatched session timing")
    read_timing(doc)
    write_new(target, dump(doc))
    return 0


def read_timing(doc: Any) -> dict[str, Any]:
    if (not isinstance(doc, dict) or set(doc) != {"schema", "t_handoff_ms", "t_reducer_ms", "vendors"}
            or doc["schema"] != TIMING_SCHEMA):
        raise Refused("timing file is not of the fixed form")
    for field in ("t_handoff_ms", "t_reducer_ms"):
        if not is_int(doc[field]) or doc[field] < 0:
            raise Refused(f"timing file: {field} must be a whole number of milliseconds")
    vendors = doc["vendors"]
    if not isinstance(vendors, dict) or set(vendors) != set(VENDORS):
        raise Refused("timing file must hold exactly the four vendors")
    out: dict[str, Any] = {"t_handoff_ms": doc["t_handoff_ms"], "t_reducer_ms": doc["t_reducer_ms"], "vendors": {}}
    for vendor in VENDORS:
        row = vendors[vendor]
        if not isinstance(row, dict) or set(row) != {"startup_ms", "call_ms"}:
            raise Refused(f"timing file, {vendor}: needs startup_ms and call_ms only")
        for field in ("startup_ms", "call_ms"):
            values = row[field]
            if (not isinstance(values, list) or len(values) < PRACTICE_RUNS
                    or not all(is_int(v) and v >= 0 for v in values)):
                raise Refused(f"timing file, {vendor}: {field} needs at least {PRACTICE_RUNS} whole numbers")
        out["vendors"][vendor] = {
            "startup_p95_ms": nearest_rank(row["startup_ms"], 95, 100),
            "call_median_ms": upper_median(row["call_ms"]),
            "call_p95_ms": nearest_rank(row["call_ms"], 95, 100),
            "startup_samples": len(row["startup_ms"]),
            "call_samples": len(row["call_ms"]),
        }
    return out


def choose_budget(timing: dict[str, Any]) -> dict[str, Any]:
    drain = max(v["call_p95_ms"] for v in timing["vendors"].values())
    needs = {vendor: v["startup_p95_ms"] + 2 * v["call_median_ms"] + drain for vendor, v in timing["vendors"].items()}
    need = max(needs.values())
    table = []
    chosen = None
    for budget in GRID_MS:
        slot_pass = (budget - timing["t_handoff_ms"] - timing["t_reducer_ms"]) // A4_SESSIONS
        fits = slot_pass >= need
        table.append({"budget_ms": budget, "a4_slot_pass_ms": slot_pass, "fits": fits})
        if fits and chosen is None:
            chosen = budget
    return {"drain_margin_ms": drain, "need_per_slot_pass_ms": need, "need_by_vendor_ms": needs,
            "grid": table, "budget_ms": chosen}


def fits_limit(limit_ms: int, need_ms: int, overhead_ms: int) -> bool:
    return (limit_ms - overhead_ms) // A4_SESSIONS >= need_ms


def load_time_policy(policy_bytes: bytes, manifest_bytes: bytes, templates_digest: str) -> str:
    """Return the policy digest after checking the S0 manifest and the fixed limit."""
    digest = sha256_hex(policy_bytes)
    try:
        manifest = parse_json(manifest_bytes, "S0 manifest")
    except Refused as exc:
        raise Refused("policy missing or digest mismatch with frozen S0 manifest") from exc
    recorded = None
    if isinstance(manifest, dict):
        table = manifest.get("sha256")
        if isinstance(table, dict):
            recorded = table.get(POLICY_DIGEST_KEY)
    if recorded != digest:
        raise Refused("policy missing or digest mismatch with frozen S0 manifest")
    if not is_hex64(templates_digest) or manifest.get("templates_sha256") != templates_digest:
        raise Refused("template commitment differs from S0 manifest")
    try:
        policy = parse_json(policy_bytes, "time policy")
    except Refused as exc:
        raise Refused("wrong grid or order") from exc
    if (not isinstance(policy, dict) or set(policy) != {"schema", "grid_ms", "practice_limit_ms"}
            or policy.get("schema") != TIME_POLICY_SCHEMA or policy.get("grid_ms") != list(GRID_MS)
            or any(not is_int(ms) for ms in policy["grid_ms"])):
        raise Refused("wrong grid or order")
    if not is_int(policy.get("practice_limit_ms")) or policy["practice_limit_ms"] != PRACTICE_LIMIT_MS:
        raise Refused("non-integer limit or limit other than 600000")
    return digest


def cmd_practice_gate(args: argparse.Namespace) -> int:
    report_bytes = read_bytes(args.practice_report, "practice report")
    screen_bytes = read_bytes(args.screen, "screen file")
    timing_bytes = read_bytes(args.timing, "timing file")
    commit_bytes = read_bytes(args.commitments, "practice commitments")
    report = parse_json(report_bytes, "practice report")
    practice = read_practice(report, parse_json(screen_bytes, "screen file"))
    timing = read_timing(parse_json(timing_bytes, "timing file"))
    commitments = parse_json(commit_bytes, "practice commitments")
    policy_bytes = read_bytes(args.time_policy, "time policy")
    manifest_bytes = read_bytes(args.manifest_s0, "S0 manifest")
    if not isinstance(commitments, dict):
        raise Refused("commitments missing digest or limit or mismatch")
    policy_digest = load_time_policy(policy_bytes, manifest_bytes, commitments.get("templates_sha256"))
    if (set(commitments) != {"templates_sha256", "seed_commitment_sha256", "time_policy_sha256", "practice_limit_ms"}
            or not is_hex64(commitments.get("templates_sha256"))
            or not is_hex64(commitments.get("seed_commitment_sha256"))
            or commitments.get("time_policy_sha256") != policy_digest
            or not is_int(commitments.get("practice_limit_ms"))
            or commitments["practice_limit_ms"] != PRACTICE_LIMIT_MS):
        raise Refused("commitments missing digest or limit or mismatch")
    leak_bytes = read_bytes(args.leak_report, "leak report")
    leak = parse_json(leak_bytes, "leak report")
    if (report.get("synthetic_only") is not True or report.get("commitments") != commitments
            or not is_int(report["commitments"]["practice_limit_ms"])
            or not is_int(report.get("practice_budget_ms"))
            or report.get("practice_budget_ms") != PRACTICE_LIMIT_MS
            or report.get("time_policy_sha256") != policy_digest
            or report.get("screen_sha256") != sha256_hex(screen_bytes)):
        raise Refused("practice report wrong digest or budget")
    if (not isinstance(leak, dict) or leak.get("schema") != "wd.study.leak_report.v1"
            or leak.get("synthetic_only") is not True or leak.get("screen_sha256") != sha256_hex(screen_bytes)
            or not isinstance(leak.get("vendors"), dict) or set(leak["vendors"]) != set(VENDORS)
            or any(not isinstance(leak["vendors"][v], dict)
                   or leak["vendors"][v].get("model") != practice[v]["model"] for v in VENDORS)):
        raise Refused("leak screen or model drift")
    out_report = need_fresh(args.out_report, "gate report")
    out_draft = need_fresh(args.out_draft, "addendum draft")
    if out_report.resolve() == out_draft.resolve():
        raise Refused("gate report and addendum draft need different names")

    reasons: list[str] = []
    for vendor in VENDORS:
        if not practice[vendor]["screen_pass"]:
            reasons.append(f"leak screen failed: {vendor}")
        if practice[vendor]["spread_stop"]:
            reasons.append(f"repeat spread above {SPREAD_MAX}: {vendor}")
    best = max(VENDORS, key=lambda v: (practice[v]["mean_m1_fault"], practice[v]["mean_m3"],
                                       -practice[v]["mean_ms"], -VENDORS.index(v)))
    best_mean = practice[best]["mean_m1_fault"]
    room = ROOM_LOW <= best_mean <= ROOM_HIGH
    if not room:
        reasons.append(f"no room to see a difference: best solo mean {float(best_mean):.4f} is outside 0.10 to 0.90")
    scorer_stop = bool(reasons)
    if (report["stop"] is not scorer_stop or report["room_eligible"] is not room
            or report["best_solo"] != (None if scorer_stop else best)):
        raise Refused("this program and the scorer's practice report disagree on stop, room or Best Solo")

    budget = choose_budget(timing)
    if not fits_limit(PRACTICE_LIMIT_MS, budget["need_per_slot_pass_ms"],
                      timing["t_handoff_ms"] + timing["t_reducer_ms"]):
        reasons.append("no grid value of B gives an A4 slot pass long enough; B is never raised above 600 s")

    vendors_out = {}
    for vendor in VENDORS:
        p = practice[vendor]
        vendors_out[vendor] = {
            "model": p["model"],
            "mean_m1_fault": float(p["mean_m1_fault"]),
            "mean_m1_legacy": float(p["mean_m1_legacy"]),
            "mean_m2_recall": float(p["mean_m2"]),
            "mean_m3_exact": float(p["mean_m3"]),
            "mean_ms": float(p["mean_ms"]),
            "leak_half_correct": p["half_correct"],
            "leak_full_correct": p["full_correct"],
            "leak_screen_pass": p["screen_pass"],
            "repeat_spread_sd": p["spread_sd"],
            "clean_controls_with_false_alarm": p["clean_alarms"],
            "clean_control_runs": CLEAN_RUNS,
            "false_alarm_rate_upper_95": round(upper_bound_rate(p["clean_alarms"], CLEAN_RUNS), 4),
            "timing": timing["vendors"][vendor],
        }
    evidence = {"practice_report_sha256": sha256_hex(report_bytes), "screen_sha256": sha256_hex(screen_bytes),
                "leak_report_sha256": sha256_hex(leak_bytes), "timing_sha256": sha256_hex(timing_bytes), "practice_commitments_sha256": sha256_hex(commit_bytes)}
    passed = not reasons
    gate = {
        "synthetic_only": True, "schema": "wd.study.s2_gate_report.v1",
        "pass": passed,
        "stage_ends_because": reasons,
        "primary_score": "m1_fault = 2H / (H + F_invalid + planted)",
        "best_solo": best if passed else None,
        "highest_solo_mean_vendor": best,
        "room_low": "0.10", "room_high": "0.90", "room_inclusive": True, "room_ok": room,
        "practice_budget_ms": PRACTICE_LIMIT_MS,
        "time_policy_sha256": policy_digest,
        "budget": budget,
        "t_handoff_ms": timing["t_handoff_ms"], "t_reducer_ms": timing["t_reducer_ms"],
        "vendors": vendors_out,
        "evidence": evidence,
        "note_on_false_alarms": f"A vendor with no false alarm in {CLEAN_RUNS} clean runs can still have a true rate up to "
                                f"{upper_bound_rate(0, CLEAN_RUNS):.3f}; a pool of four passes on every slot's false alarm.",
        "rules": "percentiles by nearest rank, median is the upper one; drain margin is the largest vendor p95 of one call; "
                 "B stays at 600000 ms. The smallest fit is diagnostic only. The A4 slot pass floor((B - T_handoff - T_reducer) / 8) must cover, for every "
                 "vendor, start-up p95 plus two median calls plus the drain margin",
    }
    write_new(out_report, dump(gate))
    if passed:
        draft = {
            "synthetic_only": True, "schema": "wd.study.s2_addendum_draft.v1",
            "status": "DRAFT. Not a manifest. The operator checks it, adds the study seed commitment in Stage 3 and freezes it.",
            "best_solo": best,
            "models": {vendor: practice[vendor]["model"] for vendor in VENDORS},
            "budget_ms": PRACTICE_LIMIT_MS,
            "time_policy_sha256": policy_digest,
            "drain_margin_ms": budget["drain_margin_ms"],
            "templates_sha256": commitments["templates_sha256"],
            "seed_commitment_sha256": None,
            "practice_seed_commitment_sha256": commitments["seed_commitment_sha256"],
            "t_handoff_ms": timing["t_handoff_ms"],
            "t_reducer_ms": timing["t_reducer_ms"],
            "grid_ms": list(GRID_MS),
            "evidence": evidence,
        }
        write_new(out_draft, dump(draft))
    print(dump(gate), end="")
    return 0 if passed else 1


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Study-W1 Stage 2 offline tools: leak screen and solo practice gate")
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("leak-plan")
    plan.add_argument("--public", required=True)
    plan.add_argument("--public-manifest", required=True)
    plan.add_argument("--out-dir", required=True)
    plan.set_defaults(run=cmd_leak_plan)
    grade = sub.add_parser("leak-grade")
    grade.add_argument("--public", required=True)
    grade.add_argument("--public-manifest", required=True)
    grade.add_argument("--oracle", required=True)
    grade.add_argument("--key-manifest", required=True)
    grade.add_argument("--answers-dir", required=True)
    grade.add_argument("--out-screen", required=True)
    grade.add_argument("--out-report", required=True)
    grade.set_defaults(run=cmd_leak_grade)
    timing = sub.add_parser("practice-timing", help="join synthetic session times to solo meter rows")
    timing.add_argument("--samples", required=True)
    timing.add_argument("--meters", required=True)
    timing.add_argument("--out-timing", required=True)
    timing.set_defaults(run=cmd_timing)
    gate = sub.add_parser("practice-gate")
    gate.add_argument("--leak-report", required=True)
    gate.add_argument("--practice-report", required=True)
    gate.add_argument("--screen", required=True)
    gate.add_argument("--timing", required=True)
    gate.add_argument("--commitments", required=True)
    gate.add_argument("--manifest-s0", required=True)
    gate.add_argument("--time-policy", required=True)
    gate.add_argument("--out-report", required=True)
    gate.add_argument("--out-draft", required=True)
    gate.set_defaults(run=cmd_practice_gate)
    check = sub.add_parser("self-check")
    check.set_defaults(run=lambda _args: (print(dump(gate_numbers()), end=""), 0)[1])
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.run(args)
    except Refused as exc:
        sys.stderr.write(f"REFUSED: {exc}\n")
        return 2
    except (OSError, UnicodeDecodeError) as exc:
        sys.stderr.write(f"REFUSED: {type(exc).__name__}: {exc}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
