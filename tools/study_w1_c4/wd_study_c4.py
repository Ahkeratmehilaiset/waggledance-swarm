"""C4 offline checker. Feed one synthetic JSON object on stdin (see test_study_c4.fixture).

Each vendor has a pinned synthetic account/model/version and five ordered sessions:
normal, retry then fresh success, over-cap and killed. limit_ms measures worker
time from first start to final stop. Over-cap means elapsed > limit, killed
means stopped at limit. Each round is one completed inference, with independent
exclusive counter samples bracketing it. Times are integer ms on one clock.
Only metadata projections are accepted. No live authorization or attestation.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys

FILES = {
    "codex": ("wd_study_meter.py", "3c5e15ed4d5f556e42db63ac9533f89126b96f097eabb4b6ba5fa99452cf2d8b"),
    "claude": ("wd_meter_claude.py", "b7d3b39cbd73ff79dee5b23a3ebdbb064bb26720dbd01535277267f936e6f98c"),
    "gemini": ("wd_meter_gemini.py", "f2c89f180a5a1b172b5a56097ad90727e11e3ad8574bb96a9655450e673cefbd"),
    "grok": ("wd_meter_grok.py", "ab28aeaee0a0b6f664d9c5704fb31ca5efa4ebbd7e7ccb0dec46a8d4397ef0cc"),
}
ORDER = (("normal", 0, "ok"), ("retry", 0, "retry"), ("retry", 1, "ok"),
         ("over_cap", 0, "over_cap"), ("kill", 0, "killed"))


class Unknown(ValueError):
    pass


def require(ok, reason="invalid_evidence"):
    if not ok:
        raise Unknown(reason)


def fields(obj, names):
    require(type(obj) is dict and obj.keys() == set(names.split()), "fields")


def number(n):
    require(type(n) is int and n >= 0, "counter_or_time")
    return n


def label(s):
    require(type(s) is str and s and s.strip() == s)
    return s


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate_key")
    return obj


def load_adapters(root):
    parsers = {}
    for vendor, (name, digest) in FILES.items():
        path = root / name
        data = path.read_bytes()
        require(hashlib.sha256(data).hexdigest() == digest, "adapter_drift")
        namespace = {"__name__": "pinned_adapter", "__file__": str(path)}
        exec(compile(data, str(path), "exec"), namespace)
        parsers[vendor] = namespace["parse_" + vendor]
    return parsers


def usage(parse, attempt, events, index):
    vendor, sid = attempt["vendor"], attempt["session"]
    model, version = attempt["model"], attempt["version"]
    if vendor == "claude":
        start, end = events[-2:]
        fields(start, "type sessionId version id")
        fields(end, "type sessionId version requestRef message")
        fields(end["message"], "id model stop_reason usage")
        require(start["type"] == "api-request" and end["type"] == "assistant"
                and start["id"] == end["requestRef"])
        result = parse(events, version, model, sid)
    else:
        row = events[-1]
        if vendor == "grok":
            require(number(row["prompt_tokens"]) > 0, "missing_prompt")
            require(row["sid"] == sid and row["loop_index"] == index, "loop_binding")
        elif vendor == "gemini":
            require(row.keys().isdisjoint({"content", "thinking", "tool_calls"}), "non_metadata")
            require(row["type"] in ("PLANNER_RESPONSE", "CHECKPOINT") and row["step_index"] == index)
        else:
            fields(row, "type payload")
            fields(row["payload"], "type info")
            fields(row["payload"]["info"], "total_token_usage last_token_usage")
        result = parse(events, expected_model=model) if vendor == "gemini" else parse(events)
    require(result is not None, "unknown_meter")
    fields(result, "input_tokens output_tokens total_tokens")
    total = number(result["total_tokens"])
    require(number(result["input_tokens"]) + number(result["output_tokens"]) == total > 0)
    return total


def reconcile(doc, parsers, checks, position):
    fields(doc, "schema synthetic pins attempts")
    require(doc["schema"] == "wd.study.c4.synthetic.v1" and doc["synthetic"] is True)
    pins = doc["pins"]
    fields(pins, " ".join(FILES))
    for pin in pins.values():
        fields(pin, "account model version")
        for value in pin.values():
            label(value)
    require(len({p["account"] for p in pins.values()}) == len(FILES), "shared_account")
    attempts = doc["attempts"]
    require(type(attempts) is list and len(attempts) == len(FILES)*len(ORDER), "matrix")
    sessions, last = set(), {}
    totals = dict.fromkeys(FILES, 0)
    progress = dict.fromkeys(FILES, 0)
    for index, a in enumerate(attempts):
        position.clear()
        position.update(row=index)
        fields(a, "vendor account model version session scenario attempt outcome rounds limit_ms")
        v, sid = a["vendor"], label(a["session"])
        require(v in pins and all(a[k] == val for k, val in pins[v].items()), "pin")
        require(sid not in sessions, "reused_session")
        sessions.add(sid)
        case = (a["scenario"], number(a["attempt"]), a["outcome"])
        require(progress[v] < len(ORDER) and case == ORDER[progress[v]], "matrix")
        position.update(vendor=v, scenario=case[0], attempt=case[1])
        progress[v] += 1
        rounds = a["rounds"]
        require(type(rounds) is list and 2 <= len(rounds) <= 64, "rounds")
        limit = number(a["limit_ms"])
        require(limit > 0)
        events, previous = [], 0
        for i, row in enumerate(rounds):
            position.update(round=i)
            fields(row, "before after start_ms stop_ms exclusive settled events")
            require(row["exclusive"] is True and row["settled"] is True, "window_unknown")
            before, after = row["before"], row["after"]
            for sample in before, after:
                fields(sample, "account session at_ms tokens")
                require(sample["account"] == a["account"] and sample["session"] == sid, "binding")
                number(sample["tokens"])
                number(sample["at_ms"])
            start, stop = number(row["start_ms"]), number(row["stop_ms"])
            require(before["at_ms"] <= start < stop <= after["at_ms"], "window")
            if v in last:
                require(last[v]["at_ms"] <= before["at_ms"]
                        and last[v]["tokens"] == before["tokens"], "overlap_or_gap")
            last[v] = after
            elapsed = stop - rounds[0]["start_ms"]
            if i+1 < len(rounds) or a["outcome"] in ("ok", "retry"):
                require(elapsed < limit, "early_cutoff")
            elif a["outcome"] == "killed":
                require(elapsed == limit, "cutoff")
            else:
                require(start - rounds[0]["start_ms"] < limit < elapsed, "over_cap")
            batch = row["events"]
            require(type(batch) is list and len(batch) == (2 if v == "claude" else 1))
            require(all(type(e) is dict for e in batch))
            events.extend(batch)
            current = usage(parsers[v], a, events, i)
            # Prefix differences retain Grok's final-prompt rule and Codex cumulative usage.
            delta = after["tokens"] - before["tokens"]
            require(delta == current - previous > 0, "delta_mismatch")
            checks.append(dict(vendor=v, scenario=a["scenario"], attempt=a["attempt"],
                               round=i, delta=delta, meter=current-previous))
            previous = current
        if v == "grok":
            require(events[-1]["prompt_tokens"] > events[0]["prompt_tokens"], "flat_prompt")
        totals[v] += previous
    require(all(n == len(ORDER) for n in progress.values()), "matrix")
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter-root", type=Path, default=Path(__file__).resolve().parents[1] / "study_w1")
    args = parser.parse_args()
    checks, position = [], {}
    result = dict(schema="wd.study.c4.report.v1", live_authorized=False,
                  status="unknown", total_tokens=None, checks=checks)
    try:
        raw = sys.stdin.buffer.read(8_388_609)
        require(len(raw) <= 8_388_608, "size")
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                         parse_constant=lambda _: require(False, "nonfinite"))
        totals = reconcile(doc, load_adapters(args.adapter_root), checks, position)
        result.update(status="synthetic_match", total_tokens=sum(totals.values()), vendor_totals=totals)
    except Unknown as exc:
        result["reason"] = str(exc)
    except Exception as exc:
        result["reason"] = "input_or_adapter_" + type(exc).__name__
    if result["status"] == "unknown":
        result["failed_at"] = position or None
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "synthetic_match" else 2


if __name__ == "__main__":
    raise SystemExit(main())
