"""Opt-in OFFLINE builder entry for the index that the local query entry reads.

The read-only local query entry of ``tools/wd_bridge_mind_session.py``
(``--mind-local-fts-query --mode fts``) only reads an index that already
exists for exactly its anchor, policy and reference time; it never builds one.
This module is the one separate place that builds such an index, for synthetic
approved input:

- It is not in the bundle package list and no query or launch path imports it.
- It runs only with its own switch ``WD_MIND_FTS_OFFLINE_BUILD_ENABLED=1``.
  The two switches of the query entry neither enable it nor are needed by it.
- It takes the SAME pinned inputs as the query entry, under the same option
  names: source anchor, content policy, quarantine, identifier terms, blocked
  markers and the three approval pins of the identifier file. The options of
  a read (mode, fleet, worker lanes, reader scope, query) are not accepted.
- The policy comes from the query entry's own function
  ``wd_bridge_mind_session._local_fts_policy_from_pins``: one piece of code
  for both, with the same order of steps, the same refusal tokens, the
  approval anchor check of the identifier file and the mandatory runtime
  sealed markers, so the index is bound to the digest a read will ask for.
- The only build call is ``wd_mind_fts_candidates.build_fresh_screened`` with
  its own rules: private quiescent directory, no replacement of an existing
  file, the 16 MiB source bound, the minimum age, refusal of the live log
  name. The caller supplies the reference time; no clock is read.
- Nothing is deleted, withdrawn, purged or retired, here or afterwards, and no
  process is started. Earlier index files stay where they are.
- Output is one JSON line with the index file name and the policy digest. No
  row text, no query text, no path and no identifier is printed; a refusal is
  one fixed token on stderr.

Ownership of the new index is the in-memory evidence of this one process and
ends with it, as for every index built by ``wd_mind_fts_candidates``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

FLAG = "--mind-offline-fts-build"
ENABLE_ENV = "WD_MIND_FTS_OFFLINE_BUILD_ENABLED"
SCHEMA = "wd.mind-fts-offline-build.v1"
AUTHORITY = "none"
REQUIRED = frozenset((
    "--source", "--source-identity", "--generation", "--boundary-offset", "--boundary-sha256",
    "--content-policy", "--content-policy-sha256", "--reference-time-utc",
    "--quarantine", "--quarantine-sha256",
    "--identifier-terms", "--identifier-terms-sha256",
    "--blocked-markers", "--blocked-markers-sha256",
    "--bundle-root", "--bundle-manifest-sha256", "--approval-reference-sha256",
    "--index-dir",
))
_REASON = re.compile(r"[a-z0-9_]{1,64}\Z")


class BuildRefused(ValueError):
    """Fixed refusal token of the offline builder entry."""


def offline_build_cli_entry(argv: list[str]) -> int:
    """Build one fresh index for exactly the given anchor, policy and time.

    Requires exact canonical argv: ``--mind-offline-fts-build`` first, then each
    valued option of ``REQUIRED`` once, in any order (no abbreviations, no
    duplicates, no ``--opt=val``, nothing else). Returns 0 and prints one JSON
    line, or returns 2 and prints one fixed refusal on stderr.
    """
    direct = fts = None
    try:
        if (not isinstance(argv, list) or not argv or argv[0] != FLAG
                or len(argv) % 2 != 1 or any(type(item) is not str for item in argv)):
            raise BuildRefused("offline_build_args")
        pairs = list(zip(argv[1::2], argv[2::2]))
        names = [key for key, _ in pairs]
        if len(set(names)) != len(names) or set(names) != REQUIRED:
            raise BuildRefused("offline_build_args")
        args = dict(pairs)
        if any(not value or value.startswith("-") for value in args.values()):
            raise BuildRefused("offline_build_args")
        if os.environ.get(ENABLE_ENV) != "1":
            raise BuildRefused("offline_build_not_enabled")
        try:
            from tools import wd_bridge_mind_session as session
            from tools import wd_mind_filtered_direct as direct, wd_mind_fts_candidates as fts
        except ImportError:
            direct = fts = None
            raise BuildRefused("offline_build_import_refused") from None
        if session._LOCAL_FTS_OFFSET.match(args["--boundary-offset"]) is None:
            raise BuildRefused("offline_build_args")
        try:
            policy = session._local_fts_policy_from_pins(direct, args)
        except session._LocalFtsRefused as exc:
            # Same fixed token as the query entry gives for the same step.
            raise BuildRefused(str(exc)) from None
        anchor = direct.SourceAnchor(
            source_identity=args["--source-identity"], generation=args["--generation"],
            boundary_offset=int(args["--boundary-offset"]),
            boundary_sha256=args["--boundary-sha256"])
        target = fts.build_fresh_screened(
            Path(args["--index-dir"]), source_path=Path(args["--source"]),
            anchor=anchor, policy=policy,
            reference_time_utc=args["--reference-time-utc"],
            max_source_bytes=direct.DEFAULT_MAX_SOURCE_BYTES)
        shown = {
            "schema": SCHEMA,
            "authority": AUTHORITY,
            "status": "BUILT",
            "synthetic_only": True,
            "index_name": target.name,
            "policy_sha256": policy.policy_sha256(),
            "cleanup": "none",
        }
        print(json.dumps(shown, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False))
        return 0
    except Exception as exc:
        reason = None
        if isinstance(exc, BuildRefused):
            reason = str(exc)
        elif direct is not None and isinstance(exc, direct.FilteredDirectRefused):
            reason = getattr(exc, "code", None)
        elif fts is not None and isinstance(exc, fts.Refused):
            reason = getattr(exc, "reason", None)
            reason = "index_" + reason if type(reason) is str else None
        # Never print paths, raw rows, identifiers or traceback details.
        if type(reason) is str and _REASON.match(reason) is not None:
            print('{"error":"mind_offline_fts_build_refused","reason":"' + reason + '","authority":"none"}',
                  file=sys.stderr)
        else:
            print('{"error":"mind_offline_fts_build_refused","authority":"none"}', file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    return offline_build_cli_entry(list(argv))


if __name__ == "__main__":
    raise SystemExit(main())
