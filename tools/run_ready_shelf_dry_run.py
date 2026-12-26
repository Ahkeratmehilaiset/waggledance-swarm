# SPDX-License-Identifier: BUSL-1.1
"""T27 Ready Shelf dry run. Read one JSON snapshot from stdin, print advisory JSON.

PowerShell example at the repository root
  Get-Content -Raw snapshot.json | python tools/run_ready_shelf_dry_run.py

Example snapshot
  {"now":9,"queue":{"101":{"class":"A","ready":1,"paths":["src/x.py"],
   "depends_on":[],"contract":[],"signature":"needed"}}}

Queue keys and dependencies are string IDs. Times are nonnegative UTC seconds.
Use ready=null until exact-head CI and votes are verified. Preserve original
ready times across refreshes. Include deletions and both sides of renames.
Only B is class B. Missing or unknown classes count as A. Use contract=[]
for verified independence, omit or use null for unknown (solo only).
Mark urgent=true only for urgent repairs. Signature states are needed,
not_required (B only) and signed. Signed rows require matching full lowercase
head and signed_head SHAs of one candidate, plus one common train ID for a group.

Optional snapshot fields are landed and shelf (ID arrays), train (1..4,
default 2), signer_away (true only on explicit operator evidence), b_in_row
(consecutive B landings, default 0) and cap (default 2 while A is eligible).
Update the counter and recompute after each change. Age then ID breaks ties.

The action describes a suggestion only. For action "none", next identifies
any held signed rows. All results identify the input, including its supplied
time, and require a fresh gate check. A digest cannot establish freshness.
Only ready repairs with landed prerequisites preempt ordinary work. An older
ordinary PR reserves shared paths and declared contracts across both classes
unless that reservation would close a cycle of dependencies and earlier waits.
Only the new reservation yields. Unlanded dependencies always block.
Unready ordinary A also holds overlapping B.
Path conflicts are reported for rechecking. A signed head retains priority
regardless of external contract overlaps, even if blocked is empty.
A younger row alone cannot displace an already prepared or signed head.
No live evidence is collected or validated. Independently recheck all gates,
votes, CI and required operator signatures on the exact head before landing.
"""

import argparse
import hashlib
import json
import re
import sys
from itertools import combinations
from unicodedata import normalize


def _name(value):
    return isinstance(value, str) and value and value == value.strip() and value.isprintable()


def _names(values):
    if not isinstance(values, (list, tuple)) or not all(map(_name, values)):
        raise ValueError("expected an array of nonblank names")
    if len(set(values)) != len(values):
        raise ValueError("duplicate name")
    return set(values)


def _path(raw):
    parts = normalize("NFC", raw.replace("\\", "/").casefold()).split("/")
    for part in parts:
        if (not part or part.endswith((" ", ".")) or re.search(r'[<>:"|?*]', part)
                or re.fullmatch(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?", part)):
            raise ValueError("ambiguous repository path")
    return "/".join(parts) + "/"  # Prefix checks must stop at a component boundary.


def _natural(value):
    return type(value) is int and value >= 0


def _validate(row):
    fields = {"class", "ready", "paths", "depends_on", "signature", "contract",
              "urgent", "train", "head", "signed_head"}
    if not isinstance(row, dict) or row.keys() - fields:
        raise ValueError("invalid PR record")
    if row.get("signature") not in ("needed", "not_required", "signed"):
        raise ValueError("missing or invalid signature state")
    if "ready" not in row or (row["ready"] is not None and not _natural(row["ready"])):
        raise ValueError("missing or invalid ready time")
    if not _name(row.get("class", "A")) or type(row.get("urgent", False)) is not bool:
        raise ValueError("invalid class or urgency")
    if "train" in row and not _name(row["train"]):
        raise ValueError("invalid train ID")
    for field in ("head", "signed_head"):
        if field in row and (not _name(row[field]) or not re.fullmatch("[0-9a-f]{40}", row[field])
                             or row[field] == "0" * 40):
            raise ValueError("expected a full lowercase Git SHA")
    if "signed_head" in row and row["signature"] != "signed":
        raise ValueError("unexpected signed_head")
    if not _names(row.get("paths")):
        raise ValueError("empty paths")
    if row.get("contract") is not None:
        _names(row["contract"])
    _names(row.get("depends_on"))


def next_landing(queue, now, landed=(), shelf=(), signer_away=False, train=2, b_in_row=0, cap=2):
    """Return advisory JSON data. The caller verifies all evidence and owns the counter."""
    if not isinstance(queue, dict) or not all(map(_name, queue)):
        raise ValueError("invalid queue")
    if not all(map(_natural, (now, train, b_in_row, cap))) or not 1 <= train <= 4:
        raise ValueError("invalid time, train size or counters")
    done = _names(landed)
    if done.intersection(queue) or type(signer_away) is not bool:
        raise ValueError("landed PR still queued or invalid signer_away")
    for row in queue.values():
        _validate(row)
    class_a = {k for k, row in queue.items() if row.get("class") != "B"}
    if not _names(shelf) <= class_a:
        raise ValueError("shelf must contain only queued class A PRs")
    shelf = list(shelf)
    urgent = {k for k, row in queue.items() if row.get("urgent")}
    unknown = {k for k, row in queue.items() if row.get("contract") is None}
    paths = {k: [_path(p) for p in row["paths"]] for k, row in queue.items()}
    contracts = {k: set(row.get("contract") or []) for k, row in queue.items()}
    deps = {k: set(row["depends_on"]) - done for k, row in queue.items()}
    ready = {k: row["ready"] for k, row in queue.items()
             if row["ready"] is not None and row["ready"] <= now}

    snapshot = [queue, now, landed, shelf, signer_away, train, b_in_row, cap]
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    blocked = {k: ["not ready"] for k in queue if k not in ready}

    def result(action, keys, why):
        return {"action": action, "next": keys, "why": why,
                "unknown_contracts": sorted(unknown), "blocked": blocked,
                "snapshot_sha256": digest, "recheck_required": True,
                "path_conflicts": [[i, j] for i, j in combinations(sorted(queue), 2)
                                   if overlap(i, j)],
                "waiting_repairs": sorted(urgent.difference(keys))}

    def overlap(a, b):
        return any(x.startswith(y) or y.startswith(x) for x in paths[a] for y in paths[b])

    def separate(keys):
        return len(keys) <= 1 or (
            not unknown.intersection(keys) and not urgent.intersection(keys)
            and all(not overlap(a, b) and contracts[a].isdisjoint(contracts[b])
                    for a, b in combinations(keys, 2))
        )

    def clear(keys):
        return (len(keys) <= train and separate(keys)
                and all(k in ready and not deps[k] for k in keys))

    signed = sorted(k for k, row in queue.items() if row["signature"] == "signed")
    # Reverse wait graph. Include hard dependencies of later and unready
    # rows up front. Add reservations in priority order, never deleting an edge.
    dependents = {k: set() for k in queue}
    for k, required in deps.items():
        for dep in required.intersection(queue):
            dependents[dep].add(k)

    def waiting_on(k):
        seen = set()
        todo = list(dependents[k])
        while todo:
            row = todo.pop()
            if row not in seen:
                seen.add(row)
                todo.extend(dependents[row] - seen)
        return seen

    older = []
    repairs = []
    a, b = [], []
    unready_a = sorted(class_a - ready.keys() - urgent)
    for k in sorted(ready, key=lambda key: (key not in urgent, ready[key], key)):
        # No reservation against a row already needed by the holder.
        # Adding outgoing waits from k cannot change who reaches k.
        waiting = waiting_on(k)
        reasons = ["dependency cycle"] if k in waiting else []
        reasons.extend("unlanded: " + dep for dep in sorted(deps[k]))
        if k not in class_a and queue[k]["signature"] == "needed":
            reasons.append("signature unresolved")
        if k not in class_a and k not in urgent and k not in signed:
            for prior in unready_a:
                if prior not in waiting and overlap(k, prior):
                    reasons.append("overlap: " + prior)
                    dependents[prior].add(k)
        for prior in older:
            if prior in waiting or k in signed:
                continue
            before = len(reasons)
            if overlap(k, prior):
                reasons.append("overlap: " + prior)
            elif k not in class_a and prior in class_a and (k in unknown or prior in unknown):
                reasons.append("unknown contract: " + prior)
            elif contracts[k] & contracts[prior]:
                reasons.append("shared contract: " + prior)
            if len(reasons) > before:
                dependents[prior].add(k)
        if k not in urgent or not reasons:
            older.append(k)
        if reasons:
            blocked[k] = reasons
        elif k in urgent:
            repairs.append(k)
        elif k in class_a:
            a.append(k)
        else:
            b.append(k)

    if signed:
        trains = {queue[k].get("train") for k in signed}
        if len(signed) > 1 and (len(trains) != 1 or None in trains):
            raise ValueError("separate signatures in flight")
        heads = {queue[k].get("head") for k in signed}
        if len(heads) != 1 or None in heads or heads != {queue[k].get("signed_head") for k in signed}:
            return result("none", signed, "missing or stale signed head")
        if any(row.get("train") in trains - {None} and k not in signed for k, row in queue.items()):
            return result("none", signed, "partially signed train")
        if not clear(signed) or (len(signed) > 1 and not set(signed) <= class_a):
            return result("none", signed, "signed set is blocked, coupled or oversized")
        return result("land", signed, "nothing passes a clear signed head")

    if repairs:
        k = repairs[0]
        if k not in shelf:
            action = "prepare this head alone and ask now" if k in class_a else "land"
            return result(action, [k], "urgent repair")
    if shelf:
        if not clear(shelf) or any(k in blocked for k in shelf):
            return result("prepare again", shelf, "shelf is blocked, coupled or oversized")
        if signer_away and b_in_row < cap:
            for k in b:
                if separate(shelf + [k]):
                    return result("land, then refresh the shelf", [k], "signer explicitly away")
        return result("keep ready", shelf, "preserve the prepared head")
    if b and (not a or b_in_row < cap):
        return result("land", b[:1], "class B before preparing a new head")
    ride = []
    for k in a:
        if separate(ride + [k]):
            ride.append(k)
            if len(ride) == train:
                break
    if ride:
        return result("prepare one head", ride, "prepare for fresh CI, votes and signature")
    return result("none", [], "nothing clear")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.parse_args()
    try:
        snapshot = json.load(sys.stdin, object_pairs_hook=_unique)
        advice = next_landing(**snapshot)
    except (ValueError, TypeError, RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps(advice, sort_keys=True))


if __name__ == "__main__":
    main()
