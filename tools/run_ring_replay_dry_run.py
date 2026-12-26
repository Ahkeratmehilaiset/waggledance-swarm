# SPDX-License-Identifier: BUSL-1.1
"""T14 offline replay. Pipe one JSON object with spec, events and now_ms to stdin.

Four distinct participants with a final hop back to the origin. No transport
or identity verification. RETURNED only describes delivery. The result field
is provisional until then. Evidence digests are supplied by the caller.
"""
from hashlib import sha256
import json
import re


def digest(obj):
    return sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode("ascii")).hexdigest()


def hexstr(s, n=64):
    return type(s) is str and len(s) == n and re.fullmatch("[0-9a-f]+", s)


def label(s):
    return type(s) is str and 0 < len(s) <= 128 and s == s.strip()


def replay(spec, events, now_ms):
    """Pure state projection. RETURNED describes delivery, never defect validity."""
    bad = {"status": "INVALID"}
    if (type(spec) is not dict or set(spec) != {
            "run", "head", "slice", "requirement", "route", "deadline_ms"}
            or type(events) is not list or len(events) > 5
            or type(now_ms) is not int or now_ms < 0):
        return bad
    route, end = spec["route"], spec["deadline_ms"]
    if (type(end) is not int or not 0 < end < 2**63 // 1000000 or not hexstr(spec["head"], 40)
            or not hexstr(spec["requirement"])
            or not label(spec["run"]) or not label(spec["slice"])
            or type(route) is not list or len(route) != 5
            or not all(map(label, route)) or route[0] != route[-1]
            or len(set(route[:4])) != 4):
        return bad
    pin = digest(["T14-v2", spec])
    step, prev, last, result = 0, pin, 0, None
    transitions = ({"OPEN": 1}, {"CLEAR": 4, "CLAIM": 2},
                   {"ACCEPT": 4, "DISPUTE": 3},
                   {"SUPPORTED": 4, "DISPUTED": 4, "UNCLEAR": 4}, {"RETURN": 5})
    for e in events:
        if (step == 5 or type(e) is not dict or set(e) != {
                "pin", "step", "lane", "prev", "at_ms", "outcome", "evidence"}
                or e["pin"] != pin or e["prev"] != prev
                or type(e["step"]) is not int or e["step"] != step
                or e["lane"] != route[step] or not hexstr(e["evidence"])
                or type(e["at_ms"]) is not int or not last <= e["at_ms"] <= now_ms
                or e["at_ms"] >= end or type(e["outcome"]) is not str
                or e["outcome"] not in transitions[step]):
            return bad
        if step in (1, 2, 3):
            result = e["outcome"]
        step, prev, last = transitions[step][e["outcome"]], digest(e), e["at_ms"]
    return dict(status="RETURNED" if step == 5 else "MISSING" if now_ms >= end else "WAIT",
                pin=pin, step=step, prev=prev, next=route[step] if step < 5 else None,
                result=result)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def main():
    import sys

    try:
        data = json.load(sys.stdin, object_pairs_hook=_unique)
        result = replay(**data)
    except (ValueError, TypeError, RecursionError):
        result = {"status": "INVALID"}
    print(json.dumps(result, sort_keys=True))
    return 2 if result["status"] == "INVALID" else 0


if __name__ == "__main__":
    raise SystemExit(main())
