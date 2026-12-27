"""Stage 0 synthetic scheduler. No provider, scoring or source execution.

worker(public, job) is a trusted fixture simulator. Return elapsed_ms (including
startup and tools), meter (ok/unknown), status (ok/retry/crash/timeout),
verdict, traces, and covered (public module IDs). replay(public, trace) is
a trusted public evaluator returning the actual integer/null. All durations
are simulated, not wall-clock enforcement. A new directory owns one block.
"""
import json
import os
from pathlib import Path
import random


ARMS = ("A1", "A2", "A3", "A4")
VENDORS = ("codex", "claude", "gemini", "grok")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def copy_json(value):
    return json.loads(encode(value))


def record(root, name, data):
    """Single writer. Atomic publication, no replacing a previous event."""
    staging = root / (name + ".partial")
    with staging.open("x", encoding="utf-8") as stream:
        stream.write(encode(data))
        stream.flush()
        os.fsync(stream.fileno())
    os.link(staging, root / (name + ".json"))
    staging.unlink()


def text(value):
    return type(value) is str and bool(value.strip())


def scalar(value):
    return value is None or type(value) is int


def trace_ok(t, ids):
    return (type(t) is dict and set(t) == {"module_id", "inputs", "expected"}
            and text(t["module_id"]) and t["module_id"] in ids
            and type(t["inputs"]) is list and 1 <= len(t["inputs"]) <= 64
            and all(map(scalar, t["inputs"])) and scalar(t["expected"]))


def validate(task):
    fields = {"schema", "task_id", "regime", "spec", "modules"}
    if (type(task) is not dict or not fields <= task.keys() <= fields | {"public_examples"}
            or task["schema"] != "wd.study.public_task.v1" or task["regime"] not in ("W", "L")
            or not text(task["task_id"]) or not text(task["spec"])
            or type(task["modules"]) is not list or not 5 <= len(task["modules"]) <= 11):
        raise ValueError("invalid public task")
    ids = []
    for m in task["modules"]:
        if (type(m) is not dict or set(m) != {"module_id", "source"}
                or not all(map(text, m.values())) or m["module_id"] in ids):
            raise ValueError("invalid public module")
        ids.append(m["module_id"])
    if "public_examples" in task:
        examples = task["public_examples"]
        if (type(examples) is not list or not 1 <= len(examples) <= 100
                or not all(trace_ok(t, ids) for t in examples)):
            raise ValueError("invalid example")
    return ids


def handoff(task, ids, traces, replay):
    """Report public discrepancies only. Worker expectations remain untrusted.

    Coverage means directly replayed targets, never self-reported activity.
    """
    failures = 0
    covered = set()
    discrepancies = []
    if replay is not None:
        for t in traces:
            try:
                actual = replay(copy_json(task), copy_json(t))
            except (ValueError, KeyError):
                # Same domain misses as the scorer. Preserve the submission.
                failures += 1
                continue
            if not scalar(actual):
                raise ValueError("invalid replay")
            covered.add(t["module_id"])
            if actual != t["expected"]:
                discrepancies.append(t)
    return dict(coverage=[int(i in covered) for i in ids], traces=discrepancies), failures


def collect(row, ids, traces):
    items = row.get("traces")
    seen = row.get("covered", [])
    verdict = row.get("verdict")
    if (type(items) is not list or len(items) > 6 or type(seen) is not list
            or not all(text(i) and i in ids for i in seen)
            or not all(trace_ok(t, ids) for t in items)
            or verdict not in ("CLEAN", "NONE", "FAULTS")
            or bool(items) != (verdict == "FAULTS")):
        return "invalid"
    # Commit only a fully serializable slot, never half a vote.
    try:
        staged = {encode(t): copy_json(t) for t in items}
    except ValueError:
        return "invalid"
    traces.update(staged)
    return verdict


def run_block(public_task, journal_dir, worker, *, best, quota_ok, order=None,
              budget_ms=600000, overhead_ms=1, reducer_ms=1, handoff_ms=1,
              replay=None, retries=1, study=False):
    """Synthetic by default. Study callers must set study=True and supply replay.
    Return all four arm results. On interruption preserve the partial block
    and refuse automatic redispatch. On unknown usage return only the
    journaled prefix, ending with an unknown arm and no complete.json. Supply order to replay an allocation.
    """
    ids = validate(public_task)
    task = copy_json(public_task)
    if order is None:
        order = random.SystemRandom().sample(ARMS, 4)
    order = list(order)
    if type(study) is not bool or ((study or replay is not None) and not callable(replay)):
        raise ValueError("study requires callable public replay")
    if (quota_ok is not True or best not in VENDORS or not callable(worker)
            or len(order) != 4 or any(a not in order for a in ARMS)
            or any(type(x) is not int or x < 0 for x in
                   (budget_ms, overhead_ms, reducer_ms, handoff_ms, retries))
            or budget_ms > 600000 or budget_ms - overhead_ms - reducer_ms - handoff_ms < 8):
        raise ValueError("preflight failed")
    root = Path(journal_dir)
    root.mkdir()
    record(root, "block", dict(task_id=task["task_id"], order=order, best=best,
                               study=study, replay_supplied=replay is not None,
                               budget_ms=budget_ms, overhead_ms=overhead_ms,
                               reducer_ms=reducer_ms, handoff_ms=handoff_ms, retries=retries))
    results = {}
    for arm in order:
        vendors = (best,) if arm == "A1" else (best,)*4 if arm == "A2" else VENDORS
        passes = 2 if arm == "A4" else 1
        charged = overhead_ms + reducer_ms + (handoff_ms if passes == 2 else 0)
        limit = (budget_ms - charged) // (passes * len(vendors))
        shared = None
        replay_errors = 0
        traces = {}
        clean = False
        supporters = {}
        contributing = set()
        raw_count = 0
        crashes = timeouts = over_limit = 0
        meter = "ok"
        for phase in range(passes):
            if phase:
                shared, replay_errors = handoff(task, ids, [traces[k] for k in sorted(traces)], replay)
                record(root, arm + "-handoff", shared)
            for slot, vendor in enumerate(vendors):
                remaining = limit
                for attempt in range(retries + 1):
                    name = f"{arm}-{phase}-{slot}-{attempt}"
                    job = dict(arm=arm, pass_index=phase, slot=slot, vendor=vendor,
                               attempt=attempt, remaining_ms=remaining, handoff=shared)
                    record(root, name + "-start", job)
                    try:
                        row = worker(copy_json(task), copy_json(job))
                    except Exception:
                        row = {}
                    if type(row) is not dict:
                        row = {}
                    elapsed = row.get("elapsed_ms")
                    status = row.get("status")
                    if type(elapsed) is not int or elapsed < 1:
                        elapsed, status, meter = remaining, "crash", "unknown"
                    if row.get("meter") != "ok":
                        meter = "unknown"
                    if elapsed > remaining or (elapsed == remaining and status in ("ok", "retry")):
                        status = "timeout"
                    if status not in ("retry", "ok", "timeout", "crash"):
                        status, meter = "crash", "unknown"
                    crashes += status == "crash"
                    timeouts += status == "timeout"
                    over_limit += status == "ok" and type(row.get("traces")) is list and len(row["traces"]) > 6
                    cost = min(elapsed, remaining)
                    charged += cost
                    remaining -= cost
                    verdict = collect(row, ids, traces) if status == "ok" and meter == "ok" else "NONE"
                    record(root, name + "-end", dict(status=status, charged_ms=cost,
                                                     elapsed_ms=elapsed, meter=meter, verdict=verdict))
                    if meter == "unknown":
                        break
                    if status == "retry" and remaining and attempt < retries:
                        continue
                    if verdict in ("CLEAN", "FAULTS"):
                        contributing.add(slot)
                        clean |= verdict == "CLEAN"
                        raw_count += len(row["traces"])
                        for trace in row["traces"]:
                            supporters.setdefault(encode(trace), set()).add(slot)
                    break
                if meter == "unknown":
                    break
            if meter == "unknown":
                break
        # Only valid outputs contribute. A4 passes share one vote per slot.
        # Canonical JSON bytes order ties without comparing null to integers.
        ranked = sorted(traces, key=lambda k: (-len(supporters[k]), k.encode("utf-8")))
        selected = ranked[:6] if meter == "ok" else []
        items = [traces[k] for k in selected]
        verdict = "FAULTS" if items else "CLEAN" if clean and meter == "ok" else "NONE"
        # Count repeated observations separately from distinct traces cut by K.
        pool = dict(raw=raw_count, distinct=len(ranked), redundant=raw_count-len(ranked),
                    truncated=max(0, len(ranked)-6),
                    support=[len(supporters[k]) for k in selected],
                    excluded_slots=sorted(set(range(len(vendors))) - contributing))
        submission = dict(schema="wd.study.submission.v1", task_id=task["task_id"],
                          arm=arm, verdict=verdict, traces=items)
        results[arm] = dict(submission=submission, meter=meter, charged_ms=charged, pool=pool,
                            crash_count=crashes, timeout_count=timeouts, over_limit_count=over_limit)
        if arm == "A4":
            results[arm]["replay_status"] = (
                "missing" if replay is None else "not_run" if shared is None
                else "partial" if replay_errors else "complete")
            results[arm]["replay_error_count"] = replay_errors
        record(root, arm + "-result", results[arm])
        if meter == "unknown":
            return results
    record(root, "complete", results)
    return results
