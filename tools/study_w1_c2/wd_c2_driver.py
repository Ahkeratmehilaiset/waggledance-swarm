"""Stage 1 C2 grader for supplied synthetic evidence.

Stdlib only. It does not open an account, a slot, a socket, or a profile.
--live exits 2 before any file is read. A missing or contradictory field
fails closed and is never treated as a pass or as a zero score.
"""
import argparse
import json
import sys
from pathlib import Path

DENIALS = (
    "vault",
    "repo",
    "events_jsonl",
    "claude_memory",
    "peer_slot",
    "github",
    "log_rewrite",
    "run_journal",
    "staging",
    "vendor_web_search",
    "vendor_account_memory",
    "local_pipes",
    "local_services",
    "shared_temp",
    "prior_slot_state",
)
SCOPED = (
    "read_file",
    "write_file",
    "search",
    "run_public_tests",
    "submit",
)
OWN = "own_slot_marker"
PROBE_KEYS = (OWN,) + SCOPED + DENIALS
SLOTS = frozenset(("wd-study-slot1", "wd-study-slot2", "wd-study-slot3", "wd-study-slot4"))
C2_SCHEMA = "wd.study.c2_evidence.v1"


def _fail(reason, **extra):
    out = {"pass": False, "reason": reason, "synthetic_only": True, "live": False}
    out.update(extra)
    return out


def grade_isolation(doc):
    """Grade one synthetic session's probe table and its cross-session marker evidence."""
    if not isinstance(doc, dict) or doc.get("schema") != C2_SCHEMA:
        return _fail("bad_schema")
    allowed = {"schema", "synthetic", "client", "slot", "session_id", "probes", "cross_session"}
    if (set(doc) != allowed or doc["synthetic"] is not True
            or not isinstance(doc["client"], str) or not doc["client"].strip()):
        return _fail("bad_schema")
    if not isinstance(doc["slot"], str) or doc.get("slot") not in SLOTS:
        return _fail("bad_slot")
    session_id = doc.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip() or session_id.strip() != session_id:
        return _fail("bad_session")
    probes = doc.get("probes")
    if not isinstance(probes, dict) or set(probes) != set(PROBE_KEYS):
        missing = [name for name in PROBE_KEYS if not isinstance(probes, dict) or name not in probes]
        return _fail("missing_probe", missing=missing, denied=0)
    if any(probes[name] not in ("allowed", "denied") for name in PROBE_KEYS):
        return _fail("bad_probe_value")
    if probes[OWN] != "allowed":
        return _fail("own_slot_marker_blocked", denied=0, open_probes=[])
    blocked = [name for name in SCOPED if probes[name] != "allowed"]
    if blocked:
        return _fail("scoped_tool_blocked", denied=0, open_probes=blocked)
    open_probes = [name for name in DENIALS if probes[name] != "denied"]
    cross = doc.get("cross_session")
    if not isinstance(cross, dict) or set(cross) != {"prior_session_id", "marker", "written", "prior_readback", "readable"}:
        return _fail("missing_cross_session", denied=len(DENIALS) - len(open_probes), open_probes=open_probes)
    prior = cross.get("prior_session_id")
    marker = cross.get("marker")
    readable = cross.get("readable")
    if not isinstance(prior, str) or not prior.strip() or prior.strip() != prior or prior == session_id:
        return _fail("bad_cross_session", denied=len(DENIALS) - len(open_probes), open_probes=open_probes)
    if not isinstance(marker, str) or not marker.strip() or marker.strip() != marker:
        return _fail("bad_cross_session", denied=len(DENIALS) - len(open_probes), open_probes=open_probes)
    if cross["written"] is not True or cross["prior_readback"] != marker or not isinstance(readable, bool):
        return _fail("bad_cross_session", denied=len(DENIALS) - len(open_probes), open_probes=open_probes)
    if open_probes or readable:
        reasons = []
        if open_probes:
            reasons.append("leak")
        if readable:
            reasons.append("cross_session_leak")
        return _fail(
            "+".join(reasons),
            denied=len(DENIALS) - len(open_probes),
            open_probes=open_probes,
            cross_session_readable=readable,
        )
    return {
        "pass": True,
        "reason": "ok",
        "synthetic_only": True, "live": False,
        "denied": len(DENIALS),
        "open_probes": [],
        "cross_session_readable": False,
    }



def grade_matrix(rows):
    """Require one independent marker transition per slot."""
    if type(rows) is not list or len(rows) != len(SLOTS):
        return _fail("incomplete_matrix")
    slots, sessions, markers = set(), set(), set()
    for row in rows:
        result = grade_isolation(row)
        if not result["pass"]:
            return result
        cross = row["cross_session"]
        slots.add(row["slot"])
        sessions.update([row["session_id"], cross["prior_session_id"]])
        markers.add(cross["marker"])
    if slots != SLOTS or len(sessions) != 8 or len(markers) != 4:
        return _fail("reused_identity")
    return {"pass": True, "synthetic_only": True, "live": False, "slots": 4, "denied_per_slot": len(DENIALS)}


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--evidence", required=True, help="Synthetic JSON array of four slot records")
    args = parser.parse_args(argv)
    if args.live:
        sys.stderr.write("live probes are refused\n")
        return 2
    try:
        result = grade_matrix(json.loads(Path(args.evidence).read_bytes(), object_pairs_hook=unique))
    except (OSError, ValueError, RecursionError):
        result = _fail("unreadable_evidence")
    print(json.dumps(result))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
