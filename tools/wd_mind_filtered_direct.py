# SPDX-License-Identifier: BUSL-1.1
"""Isolated, fail-closed filtered direct Mind search baseline (synthetic inputs only).

This standalone stdlib module provides three strictly advisory (``authority="none"``)
entry points over bounded synthetic JSONL logs:

1. ``search_filtered_direct`` — deterministic filtered direct search over the
   verified prefix ``[0..anchor.boundary_offset]`` enforcing:
   - exact five-builder source allowlist (Lead, Tools, Fable, Gemini, Grok),
   - separate authorized reader lane + reader scope enforcement,
   - strict exclusion of RCO authors, RCO-addressed routes, and review verdicts,
   - exclusion of ``removed_source_refs`` withdrawals and quarantined entries,
   - targeted PII/secret screening (preserving long identifiers/filenames,
     Finnish compounds, micro-signs, emojis, and git/SHA digests),
   - final canonical verification limited to 1..3 selected rows,
   - strictly offset-only returned hits (no ``rank_score``, no raw content),
   - zero raw-search fallback on any validation or integrity failure.

2. ``verify_candidates`` — fail-closed canonical verifier for offset-only
   candidate proposals (schema ``wd.mind-candidate-offsets.v1``, coordinated with
   ``tools/wd_mind_fts_candidates.py``). Source integrity NEVER relies on an
   index-supplied digest alone: the caller must supply an independent
   ``SourceAnchor`` verified directly against the source file bytes.

3. ``prepare_screened_index_rows`` — synthetic-only offline pre-index row
   preparation for ``tools/wd_mind_fts_candidates.py::build``. Verifies the
   caller's ``SourceAnchor``, extracts in-prefix and tail withdrawals, and
   applies builder-allowlist, RCO-route, quarantine, 60s age, and secret/PII
   screening before emitting ``screened=True`` rows (no arbitrary ``screened``
   input flag, no production caller wiring).

Never infers RCO clearance from missing RCO events (RCO events are excluded by
policy). Never grants merge, review, claim, or gate authority.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
from itertools import islice
import stat
from typing import Any, Iterable, Mapping
import unicodedata


SCHEMA_POLICY = "wd.mind-filtered-direct-policy.v1"
SCHEMA_CONTENT_POLICY_V3 = "wd.mind-content-policy.v3"
SCHEMA_CANDIDATES = "wd.mind-candidate-offsets.v1"
SCHEMA_RESULT = "wd.mind-filtered-direct-result.v1"
SCREENING_FORMAT_VERSION = "screening_v6"

CONTENT_POLICY_V3_TASK_SCOPE = "all_tasks"
CONTENT_POLICY_V3_MAX_BYTES = 65536
CONTENT_POLICY_V3_MAX_REF_ITEMS = 4096
CONTENT_POLICY_V3_MIN_CHUNK_CHARS = 16
CONTENT_POLICY_V3_MAX_CHUNK_CHARS = 300
_CONTENT_POLICY_V3_REQUIRED_KEYS = frozenset((
    "schema",
    "lanes",
    "types",
    "task_scope",
    "removed_source_refs",
    "max_message_chars",
    "max_chunk_chars",
))

AUTHORITY = "none"
SENDER_AUTHENTICATION = "UNKNOWN"
SOURCE_AUTHENTICATION = "UNKNOWN"

MAX_SELECTED_ROWS = 3
MAX_CANDIDATE_PROPOSALS = 32
MAX_QUERY_CHARS = 512
MAX_ROW_BYTES = 65536
MAX_MESSAGE_CHARS = 4096
MIN_ELIGIBLE_AGE_SECONDS = 60
DEFAULT_MAX_SOURCE_BYTES = 16 * 1024 * 1024

BUILDER_SOURCE_ALLOWLIST = frozenset((
    "codex-lead-1",
    "codex-tools-1",
    "fable-5",
    "gemini-build-1",
    "grok-build-1",
))

RCO_LANES = frozenset((
    "claude-rco-1",
    "claude-rco-2",
    "claude-rco-3",
))

AUTHORIZED_READER_LANES = frozenset((
    "codex-lead-1",
    "codex-tools-1",
    "fable-5",
    "gemini-build-1",
    "grok-build-1",
    "claude-rco-1",
    "claude-rco-2",
))

VALID_READER_SCOPES = frozenset(("own", "builders_shared"))

ALLOWED_EVENT_TYPES = frozenset((
    "claim",
    "decision",
    "done",
    "handoff",
    "message",
    "milestone",
    "progress",
    "release",
    "status",
    "test",
    "wake_request",
))

EXCLUDED_RCO_STATUSES = frozenset((
    "rco_pass",
    "rco_pass_pending_ci",
    "rco_blocked",
    "changes_requested",
    "no_changes_requested",
    "review_requested",
    "approved",
    "veto",
    "review_verdict",
    "review_approved",
    "review_rejected",
))

EXCLUDED_RCO_PAYLOAD_KEYS = frozenset((
    "rco_pass",
    "verdict",
    "review_decision",
    "changes_requested",
    "veto",
))

_RCO_ROUTING_KEYS = frozenset((
    "to",
    "to_list",
    "recipient",
    "recipients",
    "recipient_agent",
    "recipient_agents",
    "recipient_list",
    "target",
    "target_agent",
    "target_agents",
    "target_list",
    "targets",
    "destination",
    "destinations",
    "audience",
    "reply_to",
    "expected_responders",
    "responders",
    "in_reply_to_requester",
    "cc",
    "bcc",
    "addressee",
    "addressees",
    "send_to",
))

_RCO_ROUTE_WALK_MAX_DEPTH = 6
_RCO_ROUTE_WALK_MAX_NODES = 256
_RCO_ROLE_TOKEN_RE = re.compile(r"(?<![a-z0-9])rco(?:-[a-z0-9]+|[0-9]+)?(?![a-z0-9])")

QUARANTINE_STATUSES = frozenset((
    "quarantined",
    "poisoned",
    "redacted",
    "retracted",
    "withdrawn",
))

VALID_INDEX_STATES = frozenset((
    "READY",
    "STALE_TAIL",
    "REBUILD_REQUIRED",
    "BUSY",
))

_CANDIDATE_ENVELOPE_REQUIRED_KEYS = frozenset((
    "schema",
    "authority",
    "source_identity",
    "generation",
    "indexed_end_offset",
    "policy_sha256",
    "index_state",
    "candidates",
))
_CANDIDATE_ENVELOPE_OPTIONAL_KEYS = frozenset(("boundary_sha256", "proposals_truncated"))
_CANDIDATE_ITEM_OFFSET_ONLY_KEYS = frozenset(("source_offset",))
_CANDIDATE_ITEM_SPAN_KEYS = frozenset(("source_offset", "source_length"))

_HEX64_RE = re.compile(r"[0-9a-f]{64}\Z")
_TOKEN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_TS_UTC_RE = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?(?:Z|\+00:00)\Z"
)
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_NS_PER_SECOND = 1_000_000_000
_QUERY_TOKEN_RE = re.compile(r"(?:[^\W_]|[\u0300-\u036f]|[_./:-]){2,}")
_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")

# Real secret/credential detectors (deliberately avoiding >=16-char blind word
# redaction, 40/64-hex Git SHA drops, micro-sign drops, emoji drops, and
# Finnish prose "token on ..." false positives).
_CREDENTIAL_PATTERNS = (
    re.compile(r"(?i)(?<![a-z0-9])(?:sk-|gh[pousr]_|github_pat_|xox[abposr]-)[a-z0-9_-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{12,}"),
    re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"(?i)\bauthorization\s*[:=]\s*\S{8,}"),
    re.compile(
        r"(?i)(?<![a-z0-9])(?:password|passwd|pwd|secret|token|api[_-]?key"
        r"|client[_-]?secret|private[_-]?key|access[_-]?key|auth[_-]?token"
        r"|refresh[_-]?token|salasana|tunnussana|pin(?:[-_]|\s+)?koodi)"
        # "key = value", and also "key is: value" / "key on= value": a colon or an
        # equals sign after is/on is an assignment for every key word, token and
        # secret included.
        r"(?:\s+(?:is|on))?\s*[:=]\s*\S+"
    ),
    # Natural-language "is"/"on" credential assignments for explicit secret words.
    # As in the live reader the value may follow is/on directly ("password is,x").
    # The ONLY deliberate differences from the live reader's credential rule are:
    #   1. "token is/on <value>" is kept unless a colon or an equals sign with a
    #      value follows is/on, to preserve benign Finnish "token on ...";
    #   2. "secret is/on <value>" is refused only when a colon or an equals sign
    #      with a value follows is/on, or the value carries a digit, an uppercase
    #      letter or one of _/+=-, so benign Finnish prose "secret on selvä" stays.
    # Both also hold when token or secret is the tail of a longer name that the
    # pattern below does not match from its own start ("my_token on ...",
    # "xclient_secret on ...").
    re.compile(
        r"(?i)(?<![a-z0-9])(?:password|passwd|pwd|api[_-]?key"
        r"|client[_-]?secret|private[_-]?key|access[_-]?key|auth[_-]?token"
        r"|refresh[_-]?token|salasana|tunnussana|pin(?:[-_]|\s+)?koodi)\s+(?:is|on)\b\s*\S+"
    ),
    re.compile(
        r"(?<![A-Za-z0-9])[Ss][Ee][Cc][Rr][Ee][Tt]\s+(?:[Ii][Ss]|[Oo][Nn])\b\s*"
        r"(?=\S*(?:[0-9A-Z_/+=-]))\S+"
    ),
    # The live reader folds every white-space run to one space before it looks;
    # here the text is not folded, so white space is matched as a class.
    re.compile(r"-----BEGIN\s[A-Z0-9\s]*-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"),
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]*@"),
    # Structured recovery/license keys and owner-bound hex secrets (aligned with
    # wd_mind_content_query_readonly._CREDENTIAL[9..10] and _OWNER_HEX).
    re.compile(r"(?i)(?<![a-z0-9])\d{2}(?:-[a-z0-9]{4,7}){5,}(?![a-z0-9-])"),
    re.compile(r"(?i)(?<![a-z0-9])(?:[a-z0-9]{5}-){4}[a-z0-9]{5}(?![a-z0-9-])"),
    re.compile(r"(?i)(?<![a-z0-9])(?:[a-z0-9]+_)*owner\s*[:=]\s*[0-9a-f]{32,}"),
)

_HEX32_RE = re.compile(r"[0-9a-fA-F]{32,}")
_UUID_MASK_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_ISO_TIME_MASK_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?Z?)?")
_BASE64_STD_RE = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/]{32,}={0,2}(?![A-Za-z0-9+/_=-])")
_BASE64_URL_RE = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9_-]{32,}={0,2}(?![A-Za-z0-9+/_=-])")

_EMAIL_RE = re.compile(r"(?<![\w.%+-])[\w.%+-]+@[\w.+-]+")
_PLAIN_URL_RE = re.compile(r"(?i)[a-z][a-z0-9+.-]*://\S+")
_USER_HOME_PATH_RE = re.compile(r"(?i)(?:[A-Za-z]:\\Users\\[^\\\s]+|/(?:Users|home)/[^/\s]+)")
_LOCAL_PATH_PATTERNS = (
    _USER_HOME_PATH_RE,
    re.compile(r"(?i)[a-z]:[\\/]"),
    re.compile(r"(?<![A-Za-z0-9._/-])(?:~[\w.-]*/\S*|/[\w.-]*(?:/[\w.-]+)+/?)"),
    re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|(?<!\S)(?:~/|/))[^\s]*[ \t]+[A-Z][A-Za-z]+"),
)

# Structured PII detectors aligned with wd_mind_content_query_readonly.py.
_CREDIT_CARD_RE = re.compile(r"\b\d{13,19}\b")
_HETU_RE = re.compile(r"(?<!\d)[0-3]\d[01]\d\d{2}[ ./]*[+\-A-FYXWVU][ ./]*\d{3}[0-9A-Y](?!\d)")
_Y_TUNNUS_RE = re.compile(r"\b\d{7}-\d\b")
_PHONE_RE = re.compile(
    r"(?i)(?:\+\d(?:[\s-]*\d){5,}"
    r"|(?<!\w)(?:phone|tel(?:ephone)?|puhelin)(?!\w)\s*"
    r"(?:[:=#]|\bis\b|\bon\b)?\s*\+?\d(?:[\s-]*\d){4,}"
    r"|\d(?:[\s-]*\d){6,})"
)
_PHONE_EXPLICIT_RE = re.compile(
    r"(?i)(?:\+\d(?:[\s./()-]*\d){5,}"
    r"|(?<!\w)(?:phone|tel(?:ephone)?|puhelin)(?!\w)\s*"
    r"(?:[:=#-]|\bis\b|\bon\b)?\s*\+?\d(?:[\s./()-]*\d){4,})"
)
_PHONE_FIELD_RE = re.compile(r"(?i)\b(?:phone|tel(?:ephone)?|puhelin)\s*[:=#]")
_LOCAL_PHONE_RE = re.compile(r"(?<!\d)0(?:[\s_-]*\d){8,}")
_LOCAL_SEPARATED_PHONE_RE = re.compile(r"(?<!\d)0(?:[\s_./()-]*\d){8,}")
_TECH_DOTTED_VERSION_RE = re.compile(r"(?i)(?<!\w)(?:v|version\s*[:=]?\s*v?)\d+(?:\.\d+){2,}\b")
_NUMERIC_IDENTIFIER_RE = re.compile(
    r"(?i)\b(?:task(?:_id)?|branch(?:_name)?)(?!\w)\s*[:=#]?\s*"
    r"[A-Za-z][A-Za-z0-9]*(?:[-_/][A-Za-z0-9]+)+\b"
)
_DATED_TASK_IDENTIFIER_RE = re.compile(
    r"(?i)(?<!\w)(?P<prefix>[a-z][a-z0-9]*[-_/](?:[a-z0-9]+[-_/])*)"
    r"(?P<date>(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))"
    r"(?P<suffix>[-_/]\d{1,6}(?!\d))?"
    r"(?=$|[-_/]|\W)"
)
_DATED_TASK_DATE_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?!\d)"
)
_DATED_TASK_MAX_SEPARATORS = 64
_CI_RUN_RE = re.compile(
    r"(?i)\b(?:ci\s+)?run\s*(?:(?:id|number)\s*)?[:=#]?\s*(?:[1-9]\d{10,11}|1\d{9})\b"
)
_SEALED_STUDY_PATTERNS = (
    re.compile(r"(?i)\bheldout\b"),
    re.compile(r"(?i)\banswer[_-]?key\b"),
    re.compile(r"(?i)\bsealed[_-]?seed\b"),
    re.compile(r"(?i)\bsealed[_-]?study\b"),
    re.compile(r"(?i)\bgold[_-]?answer\b"),
)

_IBAN_LENGTHS = {
    code[:2]: int(code[2:])
    for code in (
        "AD24 AE23 AL28 AT20 AZ28 BA20 BE16 BG22 BH22 BR29 BY28 CH21 CR22 CY28 CZ24 DE22 DK18 DO28 EE20 EG29 ES24 FI18 "
        "FO18 FR27 GB22 GE22 GI23 GL18 GR27 GT28 HR21 HU28 IE22 IL23 IQ23 IS26 IT27 JO30 KW30 KZ20 LB28 LC32 LI21 LT20 "
        "LU20 LV21 LY25 MC27 MD24 ME22 MK19 MR27 MT31 MU30 NL18 NO15 PK24 PL28 PS29 PT25 QA29 RO24 RS22 SA24 SC31 SE24 "
        "SI19 SK24 SM27 ST25 SV28 TL23 TN24 TR26 UA29 VA22 VG24 XK20"
    ).split()
}
_IBAN_START_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])([A-Z]{2}\d{2})([A-Za-z0-9]*)(?![A-Za-z0-9_])")
_IBAN_NEXT_GROUP_RE = re.compile(r"[\s./-]+([A-Za-z0-9]+)(?![A-Za-z0-9_])")


class FilteredDirectRefused(ValueError):
    """Fail-closed fixed refusal code; never echoes raw content, paths, or secrets."""

    def __init__(self, code: str) -> None:
        if type(code) is not str or not re.fullmatch(r"[a-z0-9_]{1,64}", code):
            code = "filtered_direct_refused"
        super().__init__(code)
        self.code = code


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise FilteredDirectRefused("duplicate_json_key")
        out[key] = value
    return out


def _reject_constant(token: str) -> Any:
    raise FilteredDirectRefused("invalid_json_constant")


def canonical_event_json(event: Mapping[str, Any]) -> bytes:
    """Deterministic UTF-8 canonical JSON encoding for a single event object."""
    if not isinstance(event, Mapping):
        raise FilteredDirectRefused("event_not_object")
    try:
        return json.dumps(
            dict(event),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise FilteredDirectRefused("event_not_canonicalizable") from None


def canonical_event_sha256(event: Mapping[str, Any]) -> str:
    """SHA-256 hex digest of the canonical event JSON representation."""
    return hashlib.sha256(canonical_event_json(event)).hexdigest()


def _parse_event_line(raw_line: bytes) -> dict[str, Any]:
    if not isinstance(raw_line, (bytes, bytearray)) or not raw_line:
        raise FilteredDirectRefused("malformed_source_row")
    if len(raw_line) > MAX_ROW_BYTES:
        raise FilteredDirectRefused("row_over_budget")
    if not raw_line.endswith(b"\n") or b"\n" in raw_line[:-1]:
        raise FilteredDirectRefused("row_boundary_invalid")
    try:
        decoded = raw_line[:-1].decode("utf-8")
        obj = json.loads(
            decoded,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
    except FilteredDirectRefused:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise FilteredDirectRefused("malformed_source_row") from None
    if type(obj) is not dict:
        raise FilteredDirectRefused("malformed_source_row")
    return obj


def _assert_plain_synthetic_file(source_path: Path, *, synthetic_only: bool = True) -> Path:
    """Require an existing absolute regular local file with no symlink/reparse hops."""
    try:
        if not isinstance(source_path, (str, Path)):
            raise FilteredDirectRefused("source_path_invalid")
        path = Path(source_path)
        if not path.is_absolute() or ".." in path.parts:
            raise FilteredDirectRefused("source_path_invalid")
        if synthetic_only:
            lowered = [part.lower() for part in path.parts]
            if len(lowered) >= 3 and lowered[-3:] == [".agent-bridge", "shared", "events.jsonl"]:
                raise FilteredDirectRefused("live_log_forbidden")
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        for component in (path, *path.parents):
            info = component.lstat()
            if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & reparse_flag):
                raise FilteredDirectRefused("source_reparse_refused")
            if component == path and not stat.S_ISREG(info.st_mode):
                raise FilteredDirectRefused("source_not_regular_file")
        return path
    except FilteredDirectRefused:
        raise
    except OSError:
        raise FilteredDirectRefused("source_unreadable") from None


def _read_bounded_prefix(path: Path, boundary_offset: int, max_source_bytes: int) -> tuple[bytes, int]:
    """Read ``[0..boundary_offset]`` and return ``(prefix_bytes, total_file_bytes)``."""
    prefix, _, total_bytes = _read_bounded_snapshot(path, boundary_offset, max_source_bytes)
    return prefix, total_bytes


def _read_bounded_snapshot(
    path: Path,
    boundary_offset: int,
    max_source_bytes: int,
) -> tuple[bytes, bytes, int]:
    """Single-open-handle bounded read of ``prefix`` and ``tail`` with drift detection.

    Reads the full bounded source once from one open descriptor and rechecks
    handle and path identity so concurrent truncation, replacement, or drift
    fails closed as ``source_changed``.
    """
    if type(max_source_bytes) is not int or not 0 < max_source_bytes <= 64 * 1024 * 1024:
        raise FilteredDirectRefused("source_budget_invalid")
    if type(boundary_offset) is not int or boundary_offset < 0:
        raise FilteredDirectRefused("boundary_invalid")
    try:
        lstat_before = path.lstat()
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise FilteredDirectRefused("source_not_regular_file")
            if (before.st_dev, before.st_ino) != (lstat_before.st_dev, lstat_before.st_ino):
                raise FilteredDirectRefused("source_changed")
            if before.st_size > max_source_bytes:
                raise FilteredDirectRefused("source_over_budget")
            if boundary_offset > before.st_size:
                raise FilteredDirectRefused("boundary_out_of_range")
            raw = stream.read(max_source_bytes + 1)
            after = os.fstat(stream.fileno())
        lstat_after = path.lstat()
        if len(raw) > max_source_bytes:
            raise FilteredDirectRefused("source_over_budget")
        if (
            (after.st_dev, after.st_ino, after.st_size) != (before.st_dev, before.st_ino, before.st_size)
            or (lstat_after.st_dev, lstat_after.st_ino, lstat_after.st_size)
            != (before.st_dev, before.st_ino, before.st_size)
            or len(raw) != before.st_size
        ):
            raise FilteredDirectRefused("source_changed")
        prefix = raw[:boundary_offset]
        tail = raw[boundary_offset:]
        if boundary_offset > 0 and not prefix.endswith(b"\n"):
            raise FilteredDirectRefused("boundary_not_line_aligned")
        if tail and not tail.endswith(b"\n"):
            raise FilteredDirectRefused("tail_partial_line")
        return prefix, tail, len(raw)
    except FilteredDirectRefused:
        raise
    except OSError:
        raise FilteredDirectRefused("source_unreadable") from None


@dataclass(frozen=True)
class SourceAnchor:
    """Caller-supplied independent source anchor (never trusted from an index alone)."""

    source_identity: str
    generation: str
    boundary_offset: int
    boundary_sha256: str

    def __post_init__(self) -> None:
        if type(self.source_identity) is not str or _TOKEN_ID_RE.fullmatch(self.source_identity) is None:
            raise FilteredDirectRefused("anchor_identity_invalid")
        if type(self.generation) is not str or _TOKEN_ID_RE.fullmatch(self.generation) is None:
            raise FilteredDirectRefused("anchor_generation_invalid")
        if type(self.boundary_offset) is not int or self.boundary_offset < 0:
            raise FilteredDirectRefused("anchor_offset_invalid")
        if type(self.boundary_sha256) is not str or _HEX64_RE.fullmatch(self.boundary_sha256) is None:
            raise FilteredDirectRefused("anchor_digest_invalid")


@dataclass(frozen=True)
class FilteredDirectPolicy:
    """Explicit separation between indexed builder authors and authorized readers."""

    source_authors: frozenset[str] = field(default_factory=lambda: BUILDER_SOURCE_ALLOWLIST)
    reader_permissions: Mapping[str, frozenset[str]] = field(default_factory=dict)
    allowed_types: frozenset[str] = field(default_factory=lambda: ALLOWED_EVENT_TYPES)
    removed_source_refs: frozenset[str] = field(default_factory=frozenset)
    quarantined_event_refs: frozenset[str] = field(default_factory=frozenset)
    quarantined_task_ids: frozenset[str] = field(default_factory=frozenset)
    identifier_terms: frozenset[str] = field(default_factory=frozenset)
    extra_blocked_markers: frozenset[str] = field(default_factory=frozenset)
    block_sealed_markers: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.source_authors, frozenset) or not self.source_authors:
            raise FilteredDirectRefused("policy_sources_invalid")
        if any(author in RCO_LANES or author not in BUILDER_SOURCE_ALLOWLIST for author in self.source_authors):
            raise FilteredDirectRefused("policy_source_author_forbidden")
        if not isinstance(self.reader_permissions, Mapping) or not self.reader_permissions:
            raise FilteredDirectRefused("policy_readers_invalid")
        normalized_readers: dict[str, frozenset[str]] = {}
        for reader, scopes in self.reader_permissions.items():
            if type(reader) is not str or reader not in AUTHORIZED_READER_LANES:
                raise FilteredDirectRefused("policy_reader_unknown")
            if not isinstance(scopes, (frozenset, set, tuple, list)) or not scopes:
                raise FilteredDirectRefused("policy_reader_scopes_invalid")
            scope_set = frozenset(scopes)
            if any(type(scope) is not str or scope not in VALID_READER_SCOPES for scope in scope_set):
                raise FilteredDirectRefused("policy_reader_scopes_invalid")
            normalized_readers[reader] = scope_set
        object.__setattr__(self, "reader_permissions", normalized_readers)

        if not isinstance(self.allowed_types, frozenset) or not self.allowed_types:
            raise FilteredDirectRefused("policy_types_invalid")
        if any(t not in ALLOWED_EVENT_TYPES for t in self.allowed_types):
            raise FilteredDirectRefused("policy_type_unknown")

        for field_name in ("removed_source_refs", "quarantined_event_refs"):
            refs = getattr(self, field_name)
            if not isinstance(refs, frozenset) or any(
                type(ref) is not str or _HEX64_RE.fullmatch(ref) is None for ref in refs
            ):
                raise FilteredDirectRefused("policy_digest_ref_invalid")

        for field_name in ("quarantined_task_ids", "identifier_terms", "extra_blocked_markers"):
            items = getattr(self, field_name)
            if not isinstance(items, frozenset) or any(
                type(item) is not str or not item.strip() or len(item) > 256 for item in items
            ):
                raise FilteredDirectRefused("policy_string_set_invalid")

        if type(self.block_sealed_markers) is not bool:
            raise FilteredDirectRefused("policy_flag_invalid")

    def authorize_reader(self, reader_lane: str, reader_scope: str) -> frozenset[str]:
        """Authorize ``(reader_lane, reader_scope)`` and return permitted source authors."""
        if type(reader_lane) is not str or reader_lane not in AUTHORIZED_READER_LANES:
            raise FilteredDirectRefused("reader_unknown")
        if type(reader_scope) is not str or reader_scope not in VALID_READER_SCOPES:
            raise FilteredDirectRefused("reader_scope_invalid")
        allowed_scopes = self.reader_permissions.get(reader_lane)
        if allowed_scopes is None or reader_scope not in allowed_scopes:
            raise FilteredDirectRefused("reader_unauthorized")
        if reader_scope == "own":
            # Separate indexed authors from readers: an authorized RCO reader asking
            # for "own" gets an empty author set -> explicit OUT_OF_SCOPE (never leaks).
            return frozenset((reader_lane,)) & self.source_authors
        return self.source_authors

    def policy_sha256(self) -> str:
        """Canonical SHA-256 of policy controls without exposing raw PII identifier text."""
        identifier_digest = hashlib.sha256(
            json.dumps(sorted(term.casefold() for term in self.identifier_terms), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        payload = {
            "schema": SCHEMA_POLICY,
            "source_authors": sorted(self.source_authors),
            "reader_permissions": {
                lane: sorted(scopes) for lane, scopes in sorted(self.reader_permissions.items())
            },
            "allowed_types": sorted(self.allowed_types),
            "removed_source_refs": sorted(self.removed_source_refs),
            "quarantined_event_refs": sorted(self.quarantined_event_refs),
            "quarantined_task_ids": sorted(self.quarantined_task_ids),
            "identifier_terms_sha256": identifier_digest,
            "extra_blocked_markers": sorted(m.casefold() for m in self.extra_blocked_markers),
            "block_sealed_markers": self.block_sealed_markers,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()


def build_default_five_builder_policy(
    *,
    reader_permissions: Mapping[str, Iterable[str]] | None = None,
    removed_source_refs: Iterable[str] = (),
    quarantined_event_refs: Iterable[str] = (),
    quarantined_task_ids: Iterable[str] = (),
    identifier_terms: Iterable[str] = (),
    extra_blocked_markers: Iterable[str] = (),
    block_sealed_markers: bool = True,
) -> FilteredDirectPolicy:
    """Construct the exact five-builder policy with separate reader permissions."""
    if reader_permissions is None:
        perms: dict[str, frozenset[str]] = {
            lane: frozenset(("own", "builders_shared")) for lane in sorted(BUILDER_SOURCE_ALLOWLIST)
        }
        # RCO lanes are excluded from source_authors; they may only hold explicit
        # read-only scopes when authorized, never indexed as authors.
        perms["claude-rco-1"] = frozenset(("own", "builders_shared"))
        perms["claude-rco-2"] = frozenset(("own", "builders_shared"))
    else:
        perms = {lane: frozenset(scopes) for lane, scopes in reader_permissions.items()}
    return FilteredDirectPolicy(
        source_authors=BUILDER_SOURCE_ALLOWLIST,
        reader_permissions=perms,
        allowed_types=ALLOWED_EVENT_TYPES,
        removed_source_refs=frozenset(ref.lower() for ref in removed_source_refs),
        quarantined_event_refs=frozenset(ref.lower() for ref in quarantined_event_refs),
        quarantined_task_ids=frozenset(quarantined_task_ids),
        identifier_terms=frozenset(identifier_terms),
        extra_blocked_markers=frozenset(extra_blocked_markers),
        block_sealed_markers=block_sealed_markers,
    )


def _decode_content_policy_v3_document(document: Any) -> Mapping[str, Any]:
    if type(document) is str or type(document) in (bytes, bytearray):
        if not document or len(document) > CONTENT_POLICY_V3_MAX_BYTES:
            raise FilteredDirectRefused("policy_v3_document_invalid")
        try:
            if type(document) is str:
                encoded = document.encode("utf-8")
                if len(encoded) > CONTENT_POLICY_V3_MAX_BYTES:
                    raise FilteredDirectRefused("policy_v3_document_invalid")
                text = document
            else:
                text = bytes(document).decode("utf-8")
        except UnicodeError:
            raise FilteredDirectRefused("policy_v3_document_invalid") from None
        try:
            parsed = json.loads(
                text,
                object_pairs_hook=_unique_pairs,
                parse_constant=_reject_constant,
            )
        except FilteredDirectRefused:
            raise
        except (ValueError, RecursionError):
            raise FilteredDirectRefused("policy_v3_document_invalid") from None
        if type(parsed) is not dict:
            raise FilteredDirectRefused("policy_v3_document_invalid")
        return parsed
    if not isinstance(document, Mapping):
        raise FilteredDirectRefused("policy_v3_document_invalid")
    if any(type(key) is not str for key in document.keys()):
        raise FilteredDirectRefused("policy_v3_document_invalid")
    return document


def _parse_unique_str_collection(
    value: Any,
    *,
    allow_sets: bool,
    max_items: int,
    invalid_reason: str,
    duplicate_reason: str,
) -> frozenset[str]:
    allowed_types: tuple[type, ...] = (
        (list, tuple, frozenset, set) if allow_sets else (list, tuple)
    )
    if not isinstance(value, allowed_types):
        raise FilteredDirectRefused(invalid_reason)
    if len(value) > max_items:
        raise FilteredDirectRefused(invalid_reason)
    seen: set[str] = set()
    for item in value:
        if type(item) is not str:
            raise FilteredDirectRefused(invalid_reason)
        try:
            item.encode("utf-8")
        except UnicodeEncodeError:
            raise FilteredDirectRefused(invalid_reason) from None
        if item in seen:
            raise FilteredDirectRefused(duplicate_reason)
        seen.add(item)
    return frozenset(seen)


def filtered_direct_policy_from_content_v3(
    document: Mapping[str, Any] | bytes | bytearray | str,
    *,
    reader_permissions: Mapping[str, Iterable[str]],
    quarantined_event_refs: Iterable[str] = (),
    quarantined_task_ids: Iterable[str] = (),
    identifier_terms: Iterable[str] = (),
    extra_blocked_markers: Iterable[str] = (),
    block_sealed_markers: bool = True,
) -> FilteredDirectPolicy:
    """Convert an in-memory ``wd.mind-content-policy.v3`` object into ``FilteredDirectPolicy``.

    Library-only offline conversion (no file I/O, no runtime wiring, no CLI, no
    new reader rights). Fails closed on any unsupported constraint rather than
    silently relaxing it:
    - Requires exact closed ``wd.mind-content-policy.v3`` keys and
      ``task_scope == "all_tasks"``.
    - Refuses ``approved_source_refs`` and ``approved_tasks`` unconditionally.
    - Requires ``max_message_chars == MAX_MESSAGE_CHARS`` (4096); tighter values
      cannot be enforced by ``screen_text`` without silently relaxing them.
    - Validates ``max_chunk_chars`` strictly within v3 bounds (16..300); note
      that offset-only ``FilteredDirectPolicy`` does not perform E5 chunking
      (``max_chunk_chars`` is not a row-eligibility constraint).
    - Requires ``lanes`` to equal all five ``BUILDER_SOURCE_ALLOWLIST`` lanes
      with zero duplicates and zero RCO sources (refuses 3-core-only policies).
    - Preserves the exact non-empty ``types`` subset and strict lowercase 64-hex
      ``removed_source_refs`` with zero duplicates.
    - Requires explicit ``reader_permissions`` within existing
      ``AUTHORIZED_READER_LANES`` (no default grant, no new reader rights) and
      requires ``block_sealed_markers is True`` to preserve sealed protections.
    """
    doc = _decode_content_policy_v3_document(document)

    if "approved_source_refs" in doc:
        raise FilteredDirectRefused("policy_v3_approved_source_refs_unsupported")
    if "approved_tasks" in doc:
        raise FilteredDirectRefused("policy_v3_approved_tasks_unsupported")
    if set(doc.keys()) != _CONTENT_POLICY_V3_REQUIRED_KEYS:
        raise FilteredDirectRefused("policy_v3_keys_invalid")

    if type(doc["schema"]) is not str or doc["schema"] != SCHEMA_CONTENT_POLICY_V3:
        raise FilteredDirectRefused("policy_v3_schema_invalid")
    if type(doc["task_scope"]) is not str or doc["task_scope"] != CONTENT_POLICY_V3_TASK_SCOPE:
        raise FilteredDirectRefused("policy_v3_task_scope_invalid")

    max_msg = doc["max_message_chars"]
    if type(max_msg) is not int or not (1 <= max_msg <= MAX_MESSAGE_CHARS):
        raise FilteredDirectRefused("policy_v3_max_message_chars_invalid")
    if max_msg != MAX_MESSAGE_CHARS:
        raise FilteredDirectRefused("policy_v3_max_message_chars_unsupported")

    max_chunk = doc["max_chunk_chars"]
    if type(max_chunk) is not int or not (
        CONTENT_POLICY_V3_MIN_CHUNK_CHARS <= max_chunk <= CONTENT_POLICY_V3_MAX_CHUNK_CHARS
    ):
        raise FilteredDirectRefused("policy_v3_max_chunk_chars_invalid")

    lanes = _parse_unique_str_collection(
        doc["lanes"],
        allow_sets=False,
        max_items=CONTENT_POLICY_V3_MAX_REF_ITEMS,
        invalid_reason="policy_v3_lanes_invalid",
        duplicate_reason="policy_v3_lanes_duplicate",
    )
    if any(lane in RCO_LANES for lane in lanes):
        raise FilteredDirectRefused("policy_v3_rco_source_forbidden")
    if any(lane not in BUILDER_SOURCE_ALLOWLIST for lane in lanes):
        raise FilteredDirectRefused("policy_v3_source_lane_forbidden")
    if lanes != BUILDER_SOURCE_ALLOWLIST:
        raise FilteredDirectRefused("policy_v3_five_builders_required")

    allowed_types = _parse_unique_str_collection(
        doc["types"],
        allow_sets=False,
        max_items=CONTENT_POLICY_V3_MAX_REF_ITEMS,
        invalid_reason="policy_v3_types_invalid",
        duplicate_reason="policy_v3_types_duplicate",
    )
    if not allowed_types:
        raise FilteredDirectRefused("policy_v3_types_invalid")
    if any(event_type not in ALLOWED_EVENT_TYPES for event_type in allowed_types):
        raise FilteredDirectRefused("policy_v3_event_type_unknown")

    removed_refs = _parse_unique_str_collection(
        doc["removed_source_refs"],
        allow_sets=False,
        max_items=CONTENT_POLICY_V3_MAX_REF_ITEMS,
        invalid_reason="policy_v3_removed_refs_invalid",
        duplicate_reason="policy_v3_removed_refs_duplicate",
    )
    if any(_HEX64_RE.fullmatch(ref) is None for ref in removed_refs):
        raise FilteredDirectRefused("policy_v3_removed_ref_invalid")

    if not isinstance(reader_permissions, Mapping) or not reader_permissions:
        raise FilteredDirectRefused("policy_readers_invalid")
    explicit_readers: dict[str, frozenset[str]] = {}
    for reader, scopes in reader_permissions.items():
        if type(reader) is not str or reader not in AUTHORIZED_READER_LANES:
            raise FilteredDirectRefused("policy_reader_unknown")
        parsed_scopes = _parse_unique_str_collection(
            scopes,
            allow_sets=True,
            max_items=CONTENT_POLICY_V3_MAX_REF_ITEMS,
            invalid_reason="policy_reader_scopes_invalid",
            duplicate_reason="policy_reader_scopes_duplicate",
        )
        if not parsed_scopes or any(scope not in VALID_READER_SCOPES for scope in parsed_scopes):
            raise FilteredDirectRefused("policy_reader_scopes_invalid")
        explicit_readers[reader] = parsed_scopes

    q_refs = _parse_unique_str_collection(
        quarantined_event_refs,
        allow_sets=True,
        max_items=CONTENT_POLICY_V3_MAX_REF_ITEMS,
        invalid_reason="policy_digest_ref_invalid",
        duplicate_reason="policy_quarantined_refs_duplicate",
    )
    if any(_HEX64_RE.fullmatch(ref) is None for ref in q_refs):
        raise FilteredDirectRefused("policy_digest_ref_invalid")

    q_tasks = _parse_unique_str_collection(
        quarantined_task_ids,
        allow_sets=True,
        max_items=CONTENT_POLICY_V3_MAX_REF_ITEMS,
        invalid_reason="policy_string_set_invalid",
        duplicate_reason="policy_quarantined_tasks_duplicate",
    )
    id_terms = _parse_unique_str_collection(
        identifier_terms,
        allow_sets=True,
        max_items=CONTENT_POLICY_V3_MAX_REF_ITEMS,
        invalid_reason="policy_string_set_invalid",
        duplicate_reason="policy_identifier_terms_duplicate",
    )
    blocked_markers = _parse_unique_str_collection(
        extra_blocked_markers,
        allow_sets=True,
        max_items=CONTENT_POLICY_V3_MAX_REF_ITEMS,
        invalid_reason="policy_string_set_invalid",
        duplicate_reason="policy_extra_blocked_markers_duplicate",
    )

    if type(block_sealed_markers) is not bool or block_sealed_markers is not True:
        raise FilteredDirectRefused("policy_v3_sealed_markers_required")

    return FilteredDirectPolicy(
        source_authors=lanes,
        reader_permissions=explicit_readers,
        allowed_types=allowed_types,
        removed_source_refs=removed_refs,
        quarantined_event_refs=q_refs,
        quarantined_task_ids=q_tasks,
        identifier_terms=id_terms,
        extra_blocked_markers=blocked_markers,
        block_sealed_markers=True,
    )


def compute_source_anchor(
    source_path: Path,
    *,
    source_identity: str,
    generation: str,
    boundary_offset: int | None = None,
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
    synthetic_only: bool = True,
) -> SourceAnchor:
    """Independently hash a synthetic source file prefix to produce a ``SourceAnchor``."""
    path = _assert_plain_synthetic_file(source_path, synthetic_only=synthetic_only)
    if boundary_offset is None:
        try:
            boundary_offset = path.stat().st_size
        except OSError:
            raise FilteredDirectRefused("source_unreadable") from None
    prefix, _ = _read_bounded_prefix(path, boundary_offset, max_source_bytes)
    return SourceAnchor(
        source_identity=source_identity,
        generation=generation,
        boundary_offset=boundary_offset,
        boundary_sha256=hashlib.sha256(prefix).hexdigest(),
    )


def _has_private_marker(text: str) -> bool:
    form = text
    for _ in range(4):
        rendered = unicodedata.normalize("NFKC", form).casefold().upper()
        if any(marker in rendered for marker in ("PRIVATE_MARKER", "_DO_NOT_LEAK")):
            return True
        unescaped = _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), form)
        if unescaped == form:
            return False
        form = unescaped
    return True


def _iban_mod97_valid(compact: str) -> bool:
    rearranged = compact[4:] + compact[:4]
    remainder = 0
    for ch in rearranged:
        if "0" <= ch <= "9":
            remainder = (remainder * 10 + (ord(ch) - 48)) % 97
        elif "A" <= ch <= "Z":
            val = ord(ch) - 55
            remainder = (remainder * 100 + val) % 97
        else:
            return False
    return remainder == 1


def _has_valid_iban(text: str) -> bool:
    for match in _IBAN_START_RE.finditer(text):
        prefix = match.group(1).upper()
        expected = _IBAN_LENGTHS.get(prefix[:2])
        if expected is None:
            continue
        rest = match.group(2).upper()
        compact = prefix + rest
        if len(compact) == expected:
            if _iban_mod97_valid(compact) or sum(ch.isdigit() for ch in compact[4:]) >= 6:
                return True
            continue
        if len(compact) > expected:
            # Longer contiguous token (e.g., 40/64-char Git SHA) — never truncate.
            continue
        # Grouped IBAN separated by whitespace/dots/slashes/hyphens: accumulate
        # group-by-group and stop immediately at expected country length so
        # trailing prose is never swallowed.
        pos = match.end()
        groups: list[str] = []
        while len(compact) < expected:
            next_group = _IBAN_NEXT_GROUP_RE.match(text, pos)
            if next_group is None:
                break
            part = next_group.group(1).upper()
            groups.append(part)
            compact += part
            pos = next_group.end()
        if len(compact) == expected and groups:
            if _iban_mod97_valid(compact):
                return True
            if (
                sum(ch.isdigit() for ch in compact[4:]) >= 6
                and all(any(ch.isdigit() for ch in grp) for grp in groups[1:])
            ):
                return True
    return False


def _identifier_comparison_text(text: str) -> str:
    """Fold one side of an identifier comparison the way runtime folds row text.

    Matches ``wd_mind_content_query_readonly._normalize`` followed by
    ``_normalize_identifier``: drop format characters, apply NFKC, map
    whitespace to one space, and casefold. Credential, email, path, and IBAN
    checks keep their own text. Identifier, sealed, and blocked-marker
    comparisons also use this fold, and still accept a match on the older text.
    """
    stripped = "".join(char for char in text if unicodedata.category(char) != "Cf")
    normalized = unicodedata.normalize("NFKC", stripped)
    normalized = "".join(char for char in normalized if unicodedata.category(char) != "Cf")
    spaced = "".join(" " if char.isspace() else char for char in normalized)
    folded = unicodedata.normalize("NFKC", spaced).casefold()
    chars: list[str] = []
    for char in folded:
        if unicodedata.category(char) == "Cf":
            continue
        chars.append(" " if char.isspace() else char)
    return " ".join("".join(chars).split())


def _has_control_or_unassigned_char(text: str) -> bool:
    """Reject non-whitespace control, surrogate, private-use, or unassigned characters."""
    try:
        text.encode("utf-8", "strict")
    except UnicodeError:
        return True
    for ch in text:
        if not ch.isspace() and unicodedata.category(ch) in ("Cc", "Cs", "Co", "Cn"):
            return True
    return False


def _has_base64_secret(text: str) -> bool:
    """Detect high-entropy mixed-case+digit base64 secret runs while preserving SHAs/paths/identifiers."""
    for match in _BASE64_STD_RE.finditer(text):
        run = match.group(0)
        if _HEX32_RE.fullmatch(run):
            continue
        if any(c.isdigit() for c in run) and any(c.isupper() for c in run) and any(c.islower() for c in run):
            return True
    for match in _BASE64_URL_RE.finditer(text):
        run = match.group(0)
        if _HEX32_RE.fullmatch(run):
            continue
        if (
            any(c.isdigit() for c in run)
            and any(c.isupper() for c in run)
            and any(c.islower() for c in run)
            and (run.endswith("=") or (run.count("_") + run.count("-")) <= 3)
        ):
            return True
    return False


def _contains_phone(text: str) -> bool:
    """Trusted phone detector aligned with wd_mind_content_query_readonly._contains_phone."""
    if _PHONE_EXPLICIT_RE.search(text) or _LOCAL_PHONE_RE.search(text):
        return True
    if _LOCAL_SEPARATED_PHONE_RE.search(_TECH_DOTTED_VERSION_RE.sub(" version ", text)):
        return True
    for field_match in _PHONE_FIELD_RE.finditer(text):
        if _PHONE_RE.search(text[field_match.end() :]):
            return True
    without_ids = _NUMERIC_IDENTIFIER_RE.sub(" identifier ", text)
    words_out: list[str] = []
    for word in without_ids.split():
        if _DATED_TASK_DATE_RE.search(word) is not None:
            if sum(word.count(sep) for sep in "-_/") > _DATED_TASK_MAX_SEPARATORS:
                return True
            word = _DATED_TASK_IDENTIFIER_RE.sub(
                lambda m: m.group("prefix") + "date-redacted", word
            )
        words_out.append(word)
    without_ids = " ".join(words_out)
    without_ids = _CI_RUN_RE.sub(" run identifier ", without_ids)
    return _PHONE_RE.search(without_ids) is not None


def _has_local_path(text: str) -> bool:
    """Detect local/host filesystem paths while preserving repo-relative paths and SI units."""
    if "\\" in text:
        return True
    return any(pattern.search(text) for pattern in _LOCAL_PATH_PATTERNS)


def _has_disallowed_script(normalized: str) -> bool:
    """Reject non-Latin scripts/digits while explicitly preserving SI micro-sign/mu and emojis."""
    for ch in normalized:
        if ch == "\u03bc":  # NFKC(U+00B5 micro sign) and U+03BC Greek small mu for SI units (e.g. µs)
            continue
        category = unicodedata.category(ch)
        if category.startswith("L"):
            if not unicodedata.name(ch, "").startswith("LATIN"):
                return True
        elif category == "Nd" and not ch.isascii():
            return True
    return False


# The four markers the runtime reader drops wherever they occur in a text, also
# inside a longer word. They are the shared minimum of every policy: the check
# does not depend on ``extra_blocked_markers`` or ``block_sealed_markers``, so a
# policy built without any extras screens them exactly as the pinned session
# policy does, which lists them itself. They are not part of ``policy_sha256``.
RUNTIME_SEALED_MARKERS = ("sealed", "gold", "heldout", "judge")


def screen_text(
    text: Any,
    *,
    identifier_terms: frozenset[str] = frozenset(),
    block_sealed_markers: bool = True,
    extra_blocked_markers: frozenset[str] = frozenset(),
) -> tuple[bool, str]:
    """Screen message text for real secrets, PII, private markers, and sealed markers.

    The four ``RUNTIME_SEALED_MARKERS`` are always screened, whatever the two
    marker arguments say; those arguments can only add exclusions.

    Intentionally preserves long code/file identifiers (>=16 chars), Finnish
    compound words, micro-signs (``µs``), emojis, Git SHAs, and Finnish prose
    like ``"token on validi"``.
    """
    if type(text) is not str:
        return False, "invalid_text"
    if not text.strip() or len(text) > MAX_MESSAGE_CHARS or "\x00" in text:
        return False, "text_bounds"
    if _has_control_or_unassigned_char(text):
        return False, "text_bounds"
    if _has_private_marker(text):
        return False, "private_marker"

    normalized = unicodedata.normalize("NFKC", text)
    if _has_control_or_unassigned_char(normalized):
        return False, "text_bounds"
    comparable = _identifier_comparison_text(text)
    # Keep case for structured identifiers and keys. Check both surfaces:
    # stripping format characters can also join a key to an adjacent word.
    stripped = unicodedata.normalize("NFKC", "".join(c for c in text if unicodedata.category(c) != "Cf"))
    for surface in dict.fromkeys((normalized, stripped)):
        for pattern in _CREDENTIAL_PATTERNS:
            if pattern.search(text) or pattern.search(surface):
                return False, "secret"
        if _has_base64_secret(text) or _has_base64_secret(surface):
            return False, "secret"
        if (
            _PLAIN_URL_RE.search(text)
            or _PLAIN_URL_RE.search(surface)
            or _PLAIN_URL_RE.search(comparable)
        ):
            return False, "pii_url"
        if (
            _UUID_MASK_RE.search(text)
            or _UUID_MASK_RE.search(surface)
            or _UUID_MASK_RE.search(comparable)
        ):
            return False, "pii_uuid"
        if _EMAIL_RE.search(surface):
            return False, "pii_email"
        if _has_local_path(text) or _has_local_path(surface) or _has_local_path(comparable):
            return False, "pii_path"
        if _has_valid_iban(surface):
            return False, "pii_iban"
        non_hex = _HEX32_RE.sub(" ", surface)
        if _HETU_RE.search(non_hex):
            return False, "pii_hetu"
        if _Y_TUNNUS_RE.search(non_hex):
            return False, "pii_ytunnus"
        if _CREDIT_CARD_RE.search(non_hex):
            return False, "pii_credit_card"
        phone_surface = _ISO_TIME_MASK_RE.sub(" ", _UUID_MASK_RE.sub(" ", non_hex))
        if _contains_phone(phone_surface):
            return False, "pii_phone"
        if _has_disallowed_script(surface):
            return False, "mixed_script"

    folded = normalized.casefold()
    for term in identifier_terms:
        clean_term = _identifier_comparison_text(term)
        if clean_term and clean_term in comparable:
            return False, "pii_identifier"
    if block_sealed_markers:
        for pattern in _SEALED_STUDY_PATTERNS:
            if pattern.search(normalized) or pattern.search(comparable):
                return False, "sealed_marker"
    for marker in extra_blocked_markers:
        legacy = unicodedata.normalize("NFKC", marker).strip().casefold()
        folded_marker = _identifier_comparison_text(marker)
        if (legacy and legacy in folded) or (folded_marker and folded_marker in comparable):
            return False, "blocked_marker"
    # Shared minimum, after the policy's own markers so their reason is kept.
    for floor_marker in RUNTIME_SEALED_MARKERS:
        if floor_marker in folded or floor_marker in comparable:
            return False, "sealed_marker"
    return True, "ok"


def _folded_recipient(part: str) -> str:
    """Casefold one recipient and drop unicode whitespace inside it."""
    folded = unicodedata.normalize("NFKC", part).casefold()
    return "".join(ch for ch in folded if not ch.isspace())


def _str_targets_rco(text: str) -> bool:
    """Return True if a recipient/routing string names any RCO lane or alias."""
    if not text.strip():
        return False
    normalized = unicodedata.normalize("NFKC", text).casefold()
    for part in re.split(r"[,;]", normalized):
        # Whitespace can separate recipients or occur inside a lane name.
        for target in (_folded_recipient(part), *part.split()):
            if target.startswith("claude-rco") or re.fullmatch(r"rco-?[1-9]\d*", target):
                return True
    return False


def _role_is_rco(role: str) -> bool:
    role_low = unicodedata.normalize("NFKC", role).strip().casefold()
    return (
        role_low in ("rco", "reviewer")
        or role_low.startswith("rco")
        or "claude-rco" in role_low
        or _RCO_ROLE_TOKEN_RE.search(role_low) is not None
    )


def _route_value_targets_rco(value: Any) -> bool:
    """Bounded iterative walk over a routing field value; fails closed on malformed or over-budget input."""
    if value is None:
        return False
    if type(value) is str:
        return _str_targets_rco(value)
    if not isinstance(value, (Mapping, list)):
        return True
    stack: list[tuple[Any, int]] = [(value, 0)]
    visited = 0
    while stack:
        node, depth = stack.pop()
        visited += 1
        if visited > _RCO_ROUTE_WALK_MAX_NODES:
            return True
        if node is None:
            continue
        if type(node) is str:
            if _str_targets_rco(node):
                return True
            continue
        if type(node) in (bool, int, float):
            continue
        if depth >= _RCO_ROUTE_WALK_MAX_DEPTH:
            return True
        if isinstance(node, Mapping):
            seen_keys: set[str] = set()
            for key, val in node.items():
                if type(key) is not str:
                    return True
                key_low = unicodedata.normalize("NFKC", key).strip().casefold()
                if key_low in seen_keys:
                    return True
                seen_keys.add(key_low)
                if _str_targets_rco(key) or key_low in EXCLUDED_RCO_PAYLOAD_KEYS:
                    return True
                if key_low == "role" and type(val) is str and _role_is_rco(val):
                    return True
                stack.append((val, depth + 1))
            continue
        if isinstance(node, list):
            for item in node:
                if type(item) is str or isinstance(item, (Mapping, list)):
                    stack.append((item, depth + 1))
                else:
                    return True
            continue
        return True
    return False


def _payload_has_rco_route(payload: Mapping[str, Any]) -> bool:
    """Bounded iterative walk over payload checking review keys and nested routing fields."""
    stack: list[tuple[Any, int]] = [(payload, 0)]
    visited = 0
    while stack:
        node, depth = stack.pop()
        visited += 1
        if visited > _RCO_ROUTE_WALK_MAX_NODES:
            return True
        if isinstance(node, Mapping):
            seen_keys: set[str] = set()
            for key, val in node.items():
                if type(key) is not str:
                    return True
                key_low = unicodedata.normalize("NFKC", key).strip().casefold()
                if key_low in seen_keys:
                    return True
                seen_keys.add(key_low)
                if key_low in EXCLUDED_RCO_PAYLOAD_KEYS:
                    return True
                if key_low in _RCO_ROUTING_KEYS:
                    if _route_value_targets_rco(val):
                        return True
                    continue
                if isinstance(val, (Mapping, list)):
                    if depth >= _RCO_ROUTE_WALK_MAX_DEPTH:
                        return True
                    stack.append((val, depth + 1))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (Mapping, list)):
                    if depth >= _RCO_ROUTE_WALK_MAX_DEPTH:
                        return True
                    stack.append((item, depth + 1))
    return False


def _normalized_mapping_items(mapping: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Return ``(True, {nfkc_casefold_key: value})`` or ``(False, {})`` on invalid or colliding keys."""
    out: dict[str, Any] = {}
    for raw_key, raw_val in mapping.items():
        if type(raw_key) is not str:
            return False, {}
        key_low = unicodedata.normalize("NFKC", raw_key).strip().casefold()
        if key_low in out:
            return False, {}
        out[key_low] = raw_val
    return True, out


def _is_rco_route(row: Mapping[str, Any]) -> bool:
    agent = row.get("agent")
    if type(agent) is not str or agent in RCO_LANES or agent.startswith("claude-rco"):
        return True
    ok_row, norm_row = _normalized_mapping_items(row)
    if not ok_row:
        return True
    for key_low, raw_val in norm_row.items():
        if key_low == "role":
            if type(raw_val) is str:
                if _role_is_rco(raw_val):
                    return True
            elif raw_val is not None:
                return True
        elif key_low in ("status", "type"):
            if type(raw_val) is str:
                if unicodedata.normalize("NFKC", raw_val).strip().casefold() in EXCLUDED_RCO_STATUSES:
                    return True
            elif raw_val is not None:
                return True
        elif key_low == "to":
            if type(raw_val) is str:
                if _str_targets_rco(raw_val):
                    return True
            elif raw_val is not None:
                return True
        elif key_low in _RCO_ROUTING_KEYS and raw_val is not None:
            if _route_value_targets_rco(raw_val):
                return True
        elif key_low == "payload":
            if isinstance(raw_val, Mapping) and _payload_has_rco_route(raw_val):
                return True
            elif raw_val is not None and not isinstance(raw_val, Mapping):
                return True
    return False


def _is_quarantined(row: Mapping[str, Any], event_sha256: str, policy: FilteredDirectPolicy) -> bool:
    if event_sha256 in policy.quarantined_event_refs:
        return True
    ok_row, norm_row = _normalized_mapping_items(row)
    if not ok_row:
        return True
    task_id = norm_row.get("task_id")
    if task_id is not None:
        if type(task_id) is not str:
            return True
        norm_task_id = unicodedata.normalize("NFKC", task_id).strip()
        if task_id in policy.quarantined_task_ids or norm_task_id in policy.quarantined_task_ids:
            return True
    for q_key in ("quarantined", "quarantine"):
        if q_key in norm_row:
            q_val = norm_row[q_key]
            if q_val is not False and q_val is not None:
                return True
    status = norm_row.get("status")
    if status is not None:
        if type(status) is not str:
            return True
        if unicodedata.normalize("NFKC", status).strip().casefold() in QUARANTINE_STATUSES:
            return True
    payload = norm_row.get("payload")
    if payload is not None:
        if not isinstance(payload, Mapping):
            return True
        ok_payload, norm_payload = _normalized_mapping_items(payload)
        if not ok_payload:
            return True
        for q_key in ("quarantined", "quarantine"):
            if q_key in norm_payload:
                q_val = norm_payload[q_key]
                if q_val is not False and q_val is not None:
                    return True
    return False


def _format_utc_timestamp(whole_dt: datetime, subsec_ns: int) -> str:
    base = whole_dt.isoformat()[:19]
    if subsec_ns == 0:
        return f"{base}Z"
    if subsec_ns % 1_000 == 0:
        return f"{base}.{subsec_ns // 1_000:06d}Z"
    return f"{base}.{subsec_ns:09d}Z"


def _utc_datetime_to_ns(whole_dt: datetime, subsec_ns: int) -> int:
    delta = whole_dt - _UTC_EPOCH
    return (delta.days * 86400 + delta.seconds) * _NS_PER_SECOND + subsec_ns


def _parse_utc_timestamp(value: Any, refusal_code: str) -> tuple[int, str]:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise FilteredDirectRefused(refusal_code)
        utc_dt = value.astimezone(timezone.utc)
        whole_dt = utc_dt.replace(microsecond=0)
        subsec_ns = utc_dt.microsecond * 1_000
        return _utc_datetime_to_ns(whole_dt, subsec_ns), _format_utc_timestamp(whole_dt, subsec_ns)
    if type(value) is not str:
        raise FilteredDirectRefused(refusal_code)
    match = _TS_UTC_RE.fullmatch(value)
    if match is None:
        raise FilteredDirectRefused(refusal_code)
    base_str, frac_str = match.group(1), match.group(2)
    try:
        whole_dt = datetime.fromisoformat(base_str + "+00:00")
    except ValueError:
        raise FilteredDirectRefused(refusal_code) from None
    if whole_dt.tzinfo is None or whole_dt.utcoffset() != timedelta(0):
        raise FilteredDirectRefused(refusal_code)
    subsec_ns = int(frac_str.ljust(9, "0")) if frac_str is not None else 0
    return _utc_datetime_to_ns(whole_dt, subsec_ns), _format_utc_timestamp(whole_dt, subsec_ns)


def _validate_min_eligible_age(min_eligible_age_seconds: int) -> int:
    if type(min_eligible_age_seconds) is not int or min_eligible_age_seconds < MIN_ELIGIBLE_AGE_SECONDS:
        raise FilteredDirectRefused("min_eligible_age_invalid")
    return min_eligible_age_seconds


def _validate_row_for_policy(
    row: Mapping[str, Any],
    event_sha256: str,
    policy: FilteredDirectPolicy,
    effective_authors: frozenset[str],
    *,
    reference_ns: int,
    min_eligible_age_seconds: int = MIN_ELIGIBLE_AGE_SECONDS,
    extra_withdrawn_refs: frozenset[str] = frozenset(),
) -> tuple[bool, str]:
    """Fail-closed per-row eligibility check with deterministic 60s quarantine age."""
    ok_row, norm_row = _normalized_mapping_items(row)
    if not ok_row:
        return False, "row_keys_invalid"
    for str_field in ("task_id", "status", "role"):
        val = norm_row.get(str_field)
        if val is not None and type(val) is not str:
            return False, f"{str_field}_invalid"
    payload = norm_row.get("payload")
    if payload is not None and not isinstance(payload, Mapping):
        return False, "payload_invalid"
    agent = row.get("agent")
    if type(agent) is not str or agent not in BUILDER_SOURCE_ALLOWLIST:
        return False, "author_not_builder"
    if _is_rco_route(row):
        return False, "rco_route_excluded"
    if agent not in policy.source_authors or agent not in effective_authors:
        return False, "author_not_permitted"
    event_type = row.get("type")
    if type(event_type) is not str or event_type not in policy.allowed_types:
        return False, "type_not_permitted"
    ts_utc = row.get("ts_utc")
    if type(ts_utc) is not str or _TS_UTC_RE.fullmatch(ts_utc) is None:
        return False, "timestamp_invalid"
    try:
        row_ns, _ = _parse_utc_timestamp(ts_utc, "timestamp_invalid")
    except FilteredDirectRefused:
        return False, "timestamp_invalid"
    if row_ns > reference_ns:
        return False, "future_timestamp"
    if (reference_ns - row_ns) < min_eligible_age_seconds * _NS_PER_SECOND:
        return False, "quarantine_age_window"
    if event_sha256 in policy.removed_source_refs or event_sha256 in extra_withdrawn_refs:
        return False, "removed_source_ref"
    if _is_quarantined(row, event_sha256, policy):
        return False, "quarantined"
    ok_text, reason = screen_text(
        row.get("message"),
        identifier_terms=policy.identifier_terms,
        block_sealed_markers=policy.block_sealed_markers,
        extra_blocked_markers=policy.extra_blocked_markers,
    )
    if not ok_text:
        return False, reason
    return True, "ok"


def _extract_withdrawals(rows: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """Fail-closed extraction of canonical withdrawal digests from prefix and tail rows.

    Any malformed revocation record (bad container type, non-64-hex digest, or a
    withdrawal event missing valid targets) raises ``malformed_revocation_record``
    so a broken revocation can never be silently ignored.
    """
    withdrawn: set[str] = set()
    for row in rows:
        is_explicit_withdrawal_event = (
            type(row.get("type")) is str and row["type"].strip().lower() == "withdrawal"
        )
        # Top-level revocation fields (if present) must also be well-formed.
        found_for_row = 0
        for top_key in ("removed_source_refs", "withdrawn_event_sha256"):
            if top_key in row and row[top_key] is not None:
                found_for_row += _collect_revocation_field(top_key, row[top_key], withdrawn)

        payload = row.get("payload")
        if is_explicit_withdrawal_event and not isinstance(payload, Mapping):
            raise FilteredDirectRefused("malformed_revocation_record")
        if isinstance(payload, Mapping):
            for key in ("removed_source_refs", "withdrawn_event_sha256"):
                if key in payload and payload[key] is not None:
                    found_for_row += _collect_revocation_field(key, payload[key], withdrawn)

        if is_explicit_withdrawal_event and found_for_row == 0:
            raise FilteredDirectRefused("malformed_revocation_record")
    return frozenset(withdrawn)


def _collect_revocation_field(key: str, value: Any, withdrawn: set[str]) -> int:
    count = 0
    if key == "removed_source_refs":
        if type(value) is not list:
            raise FilteredDirectRefused("malformed_revocation_record")
        for ref in value:
            if type(ref) is not str:
                raise FilteredDirectRefused("malformed_revocation_record")
            low = ref.lower()
            if _HEX64_RE.fullmatch(low) is None:
                raise FilteredDirectRefused("malformed_revocation_record")
            withdrawn.add(low)
            count += 1
    elif key == "withdrawn_event_sha256":
        if type(value) is not str:
            raise FilteredDirectRefused("malformed_revocation_record")
        low = value.lower()
        if _HEX64_RE.fullmatch(low) is None:
            raise FilteredDirectRefused("malformed_revocation_record")
        withdrawn.add(low)
        count += 1
    return count


def _tokenize_query(query: str) -> tuple[str, tuple[str, ...]]:
    if type(query) is not str:
        raise FilteredDirectRefused("query_invalid")
    cleaned = unicodedata.normalize("NFKC", query).strip()
    if not cleaned or len(cleaned) > MAX_QUERY_CHARS or "\x00" in cleaned:
        raise FilteredDirectRefused("query_invalid")
    folded = cleaned.casefold()
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _QUERY_TOKEN_RE.finditer(folded):
        raw_tok = match.group(0)
        if raw_tok not in seen:
            seen.add(raw_tok)
            tokens.append(raw_tok)
    if not tokens:
        raise FilteredDirectRefused("query_invalid")
    return folded, tuple(tokens)


def _compile_query_matchers(query_tokens: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    """Compile boundary-aware matchers so identifiers never bleed across subtokens."""
    return tuple(
        re.compile(
            r"(?<!\w)(?<![\u0300-\u036f])"
            + re.escape(tok)
            + r"(?!\w)(?![\u0300-\u036f])(?!\.\w)"
        )
        for tok in query_tokens
    )


def _validate_max_results(max_results: int) -> int:
    if type(max_results) is not int or not 1 <= max_results <= MAX_SELECTED_ROWS:
        raise FilteredDirectRefused("max_results_invalid")
    return max_results


def _verify_anchor_snapshot(
    path: Path,
    anchor: SourceAnchor,
    max_source_bytes: int,
) -> tuple[bytes, bytes, int]:
    """Atomically read and verify ``prefix`` against ``anchor`` plus appended ``tail``."""
    if not isinstance(anchor, SourceAnchor):
        raise FilteredDirectRefused("anchor_invalid")
    prefix, tail, total_bytes = _read_bounded_snapshot(path, anchor.boundary_offset, max_source_bytes)
    actual_sha = hashlib.sha256(prefix).hexdigest()
    if not hmac.compare_digest(actual_sha, anchor.boundary_sha256):
        raise FilteredDirectRefused("boundary_mismatch")
    return prefix, tail, total_bytes


def _canonical_reverify_selected_offsets(
    verified_prefix: bytes,
    selected_spans: list[tuple[int, int | None]],
    *,
    policy: FilteredDirectPolicy,
    effective_authors: frozenset[str],
    reference_ns: int,
    min_eligible_age_seconds: int,
    extra_withdrawn_refs: frozenset[str],
    strict_eligibility: bool,
    max_verified: int | None = None,
    token_matchers: tuple[re.Pattern[str], ...] | None = None,
) -> list[dict[str, Any]]:
    """Final canonical verification strictly capped at 1..3 returned rows.

    Slices selected bytes directly from the already anchor-verified ``verified_prefix``
    in memory (never reopening the source file, eliminating reopen TOCTOU drift).
    Accepts ``(offset, length)`` or offset-only ``(offset, None)`` and returns
    strictly offset-only verified references (no ``rank_score``, no content).

    When ``max_verified`` is omitted (e.g. ``search_filtered_direct``), input
    ``selected_spans`` is strictly capped at ``MAX_SELECTED_ROWS`` (3). When
    ``max_verified`` is supplied (``verify_candidates``), up to
    ``MAX_CANDIDATE_PROPOSALS`` (32) candidate spans are examined in order and
    the result cap is applied *after* policy eligibility and optional direct
    query-term matching.
    """
    if max_verified is None:
        if len(selected_spans) > MAX_SELECTED_ROWS:
            raise FilteredDirectRefused("selected_rows_over_limit")
        result_cap = MAX_SELECTED_ROWS
    else:
        result_cap = _validate_max_results(max_verified)
        if len(selected_spans) > MAX_CANDIDATE_PROPOSALS:
            raise FilteredDirectRefused("candidate_list_invalid")
    boundary_offset = len(verified_prefix)
    verified: list[dict[str, Any]] = []
    seen_offsets: set[int] = set()
    for offset, length in selected_spans:
        if type(offset) is not int or offset < 0 or offset >= boundary_offset:
            raise FilteredDirectRefused("candidate_span_invalid")
        if length is not None and (
            type(length) is not int
            or length <= 0
            or length > MAX_ROW_BYTES
            or offset + length > boundary_offset
        ):
            raise FilteredDirectRefused("candidate_span_invalid")
        if offset in seen_offsets:
            continue
        seen_offsets.add(offset)
        if offset > 0 and verified_prefix[offset - 1 : offset] != b"\n":
            raise FilteredDirectRefused("candidate_boundary_invalid")
        if length is not None:
            raw_line = verified_prefix[offset : offset + length]
            if len(raw_line) != length:
                raise FilteredDirectRefused("candidate_short_read")
            actual_length = length
        else:
            nl_index = verified_prefix.find(b"\n", offset, min(boundary_offset, offset + MAX_ROW_BYTES))
            if nl_index < 0:
                raise FilteredDirectRefused("candidate_boundary_invalid")
            actual_length = (nl_index - offset) + 1
            raw_line = verified_prefix[offset : offset + actual_length]
        row = _parse_event_line(raw_line)
        event_sha = canonical_event_sha256(row)
        ok, _ = _validate_row_for_policy(
            row,
            event_sha,
            policy,
            effective_authors,
            reference_ns=reference_ns,
            min_eligible_age_seconds=min_eligible_age_seconds,
            extra_withdrawn_refs=extra_withdrawn_refs,
        )
        if not ok:
            if strict_eligibility:
                raise FilteredDirectRefused("selected_row_reverify_failed")
            continue
        if token_matchers is not None:
            haystack = unicodedata.normalize("NFKC", row["message"]).casefold()
            if not all(matcher.search(haystack) is not None for matcher in token_matchers):
                if strict_eligibility:
                    raise FilteredDirectRefused("selected_row_reverify_failed")
                continue
        verified.append(
            {
                "source_offset": offset,
                "source_length": actual_length,
                "source_event_sha256": event_sha,
                "verification": "CANONICAL_ROW_VERIFIED",
            }
        )
        if len(verified) >= result_cap:
            break
    return verified


def _parse_prefix_and_all_withdrawals(
    prefix: bytes,
    tail: bytes,
) -> tuple[list[tuple[int, int, dict[str, Any], str]], frozenset[str]]:
    """Parse all prefix and tail rows and collect all in-prefix + tail withdrawals."""
    parsed_prefix: list[tuple[int, int, dict[str, Any], str]] = []
    for offset, length, raw_line in _iter_prefix_lines(prefix):
        row = _parse_event_line(raw_line)
        parsed_prefix.append((offset, length, row, canonical_event_sha256(row)))

    tail_rows: list[dict[str, Any]] = []
    if tail:
        for raw_line in tail.splitlines(keepends=True):
            tail_rows.append(_parse_event_line(raw_line))

    in_prefix_withdrawals = _extract_withdrawals(row for _, _, row, _ in parsed_prefix)
    tail_withdrawals = _extract_withdrawals(tail_rows)
    return parsed_prefix, in_prefix_withdrawals | tail_withdrawals


def _iter_prefix_lines(prefix: bytes) -> Iterable[tuple[int, int, bytes]]:
    offset = 0
    for raw_line in prefix.splitlines(keepends=True):
        length = len(raw_line)
        yield offset, length, raw_line
        offset += length


def prepare_screened_index_rows(
    *,
    source_path: Path,
    anchor: SourceAnchor,
    policy: FilteredDirectPolicy,
    reference_time_utc: datetime | str,
    min_eligible_age_seconds: int = MIN_ELIGIBLE_AGE_SECONDS,
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
) -> list[dict[str, Any]]:
    """Prepare screened, policy-eligible rows from a synthetic JSONL log for ``fts.build``.

    Synthetic-only offline callable (never permits live bridge logs and accepts
    no arbitrary caller-supplied ``screened`` flag). Verifies ``anchor`` against
    a single-open-handle snapshot of ``source_path``, collects in-prefix and
    appended tail withdrawals fail-closed, and filters every prefix row through
    ``_validate_row_for_policy`` (five-builder allowlist, RCO author/route/verdict
    exclusion, removals/quarantine, >=60s quarantine age, and ``screen_text``)
    before emitting ``{source_offset, source_length, text, screened: True}``.
    """
    if not isinstance(policy, FilteredDirectPolicy):
        raise FilteredDirectRefused("policy_invalid")
    reference_ns, _ = _parse_utc_timestamp(reference_time_utc, "reference_time_invalid")
    min_age = _validate_min_eligible_age(min_eligible_age_seconds)
    path = _assert_plain_synthetic_file(source_path, synthetic_only=True)
    prefix, tail, _ = _verify_anchor_snapshot(path, anchor, max_source_bytes)
    parsed_rows, all_withdrawals = _parse_prefix_and_all_withdrawals(prefix, tail)

    prepared: list[dict[str, Any]] = []
    for offset, length, row, event_sha in parsed_rows:
        ok, _ = _validate_row_for_policy(
            row,
            event_sha,
            policy,
            policy.source_authors,
            reference_ns=reference_ns,
            min_eligible_age_seconds=min_age,
            extra_withdrawn_refs=all_withdrawals,
        )
        if not ok:
            continue
        prepared.append(
            {
                "source_offset": offset,
                "source_length": length,
                "text": row["message"],
                "screened": True,
            }
        )
    return prepared


# Facts about the limits of one answer, stated inside ``coverage``. Every value
# is a fixed token, a bool or the caller's own limit: no row text, offset,
# count of matches or identifier is added by them.
RESULT_LIMIT_KEYS = ("negative_basis", "max_results", "result_cap_reached", "more_matches", "candidate_scan")
NEGATIVE_BASIS_FULL_SCAN = "FULL_COVERED_PREFIX_SCAN"
NEGATIVE_BASIS_CANDIDATES = "CANDIDATE_SET_ONLY"
LIMITS_NOT_EVALUATED = "NOT_EVALUATED"
_NEGATIVE_BASIS_TOKENS = frozenset((NEGATIVE_BASIS_FULL_SCAN, NEGATIVE_BASIS_CANDIDATES, LIMITS_NOT_EVALUATED))
_MORE_MATCHES_TOKENS = frozenset(("YES", "NO", "UNKNOWN", "NONE_AMONG_CANDIDATES", LIMITS_NOT_EVALUATED))
_CANDIDATE_SCAN_TOKENS = frozenset(("NOT_APPLICABLE", "COMPLETE", "INCOMPLETE", LIMITS_NOT_EVALUATED))


def _result_limits(
    *,
    negative_basis: str,
    max_results: int,
    returned: int,
    more_matches: str,
    candidate_scan: str,
) -> dict[str, Any]:
    """What an answer does and does not establish, as five ``coverage`` fields.

    ``negative_basis`` says what a ``NOT_FOUND`` rests on. After a scan of every
    row of the covered prefix it is a negative for that prefix under this
    policy. After verification of index candidates it only says that none of
    the proposed candidates verified; it is not a statement about the source.
    ``result_cap_reached`` and ``more_matches`` say whether the 1..3 row limit
    cut the list: the full scan knows (``YES`` or ``NO``); the candidate route
    can only say ``NONE_AMONG_CANDIDATES`` or ``UNKNOWN``. ``candidate_scan``
    is ``INCOMPLETE`` when the index had more proposals than the envelope
    carries or the query has a token the index cannot hold.
    """
    if (negative_basis not in _NEGATIVE_BASIS_TOKENS or more_matches not in _MORE_MATCHES_TOKENS
            or candidate_scan not in _CANDIDATE_SCAN_TOKENS
            or type(max_results) is not int or type(returned) is not int):
        raise FilteredDirectRefused("result_limits_invalid")
    return {
        "negative_basis": negative_basis,
        "max_results": max_results,
        "result_cap_reached": returned >= max_results,
        "more_matches": more_matches,
        "candidate_scan": candidate_scan,
    }


def search_filtered_direct(
    *,
    source_path: Path,
    anchor: SourceAnchor,
    policy: FilteredDirectPolicy,
    reader_lane: str,
    reader_scope: str,
    query: str,
    reference_time_utc: datetime | str,
    min_eligible_age_seconds: int = MIN_ELIGIBLE_AGE_SECONDS,
    max_results: int = MAX_SELECTED_ROWS,
    task_id: str | None = None,
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
    synthetic_only: bool = True,
) -> dict[str, Any]:
    """Filtered direct search baseline on synthetic JSONL inputs (offset-only hits).

    Fail-closed: never falls back to raw unfiltered grep. Enforces 60s minimum
    quarantine age against caller-supplied deterministic ``reference_time_utc``.
    Final canonical verification is limited to 1..3 selected rows bound directly
    to the anchor-verified prefix bytes in memory.
    """
    if not isinstance(policy, FilteredDirectPolicy):
        raise FilteredDirectRefused("policy_invalid")
    reference_ns, ref_iso = _parse_utc_timestamp(reference_time_utc, "reference_time_invalid")
    min_age = _validate_min_eligible_age(min_eligible_age_seconds)
    limit = _validate_max_results(max_results)
    if task_id is not None and (type(task_id) is not str or _TOKEN_ID_RE.fullmatch(task_id) is None):
        raise FilteredDirectRefused("task_id_invalid")
    folded_query, query_tokens = _tokenize_query(query)
    effective_authors = policy.authorize_reader(reader_lane, reader_scope)
    path = _assert_plain_synthetic_file(source_path, synthetic_only=synthetic_only)
    prefix, tail, total_bytes = _verify_anchor_snapshot(path, anchor, max_source_bytes)
    uncovered_tail = total_bytes - anchor.boundary_offset

    parsed_rows, all_withdrawals = _parse_prefix_and_all_withdrawals(prefix, tail)

    if not effective_authors:
        return {
            "schema": SCHEMA_RESULT,
            "mode": "filtered_direct",
            "authority": AUTHORITY,
            "sender_authentication": SENDER_AUTHENTICATION,
            "source_authentication": SOURCE_AUTHENTICATION,
            "raw_fallback_used": False,
            "rco_clearance_inferred": False,
            "rco_events_excluded_by_policy": True,
            "status": "OUT_OF_SCOPE",
            "reader_lane": reader_lane,
            "reader_scope": reader_scope,
            "policy_sha256": policy.policy_sha256(),
            "coverage": {
                "source_identity": anchor.source_identity,
                "generation": anchor.generation,
                "covered_end_offset": anchor.boundary_offset,
                "total_bytes": total_bytes,
                "uncovered_tail_bytes": uncovered_tail,
                "reference_time_utc": ref_iso,
                "min_eligible_age_seconds": min_age,
                "indexed_authors": sorted(policy.source_authors),
                "effective_authors": [],
                **_result_limits(
                    negative_basis=LIMITS_NOT_EVALUATED, max_results=limit, returned=0,
                    more_matches=LIMITS_NOT_EVALUATED, candidate_scan="NOT_APPLICABLE"),
            },
            "results": [],
        }

    token_matchers = _compile_query_matchers(query_tokens)
    scored_spans: list[tuple[int, int, int, int]] = []
    for offset, length, row, event_sha in parsed_rows:
        if task_id is not None and row.get("task_id") != task_id:
            continue
        ok, _ = _validate_row_for_policy(
            row,
            event_sha,
            policy,
            effective_authors,
            reference_ns=reference_ns,
            min_eligible_age_seconds=min_age,
            extra_withdrawn_refs=all_withdrawals,
        )
        if not ok:
            continue
        haystack = unicodedata.normalize("NFKC", row["message"]).casefold()
        if not all(matcher.search(haystack) is not None for matcher in token_matchers):
            continue
        phrase_hit = 1 if folded_query in haystack else 0
        matched_tokens = len(query_tokens)
        # Internal ranking only — never emitted in returned hits.
        scored_spans.append((phrase_hit, matched_tokens, offset, length))

    scored_spans.sort(key=lambda item: (-item[0], -item[1], -item[2]))
    selected: list[tuple[int, int | None]] = [(offset, length) for _, _, offset, length in scored_spans[:limit]]

    # Final canonical verification strictly limited to the 1..3 selected rows,
    # bound directly to verified prefix bytes (zero file reopen).
    verified_hits = _canonical_reverify_selected_offsets(
        prefix,
        selected,
        policy=policy,
        effective_authors=effective_authors,
        reference_ns=reference_ns,
        min_eligible_age_seconds=min_age,
        extra_withdrawn_refs=all_withdrawals,
        strict_eligibility=True,
    )

    return {
        "schema": SCHEMA_RESULT,
        "mode": "filtered_direct",
        "authority": AUTHORITY,
        "sender_authentication": SENDER_AUTHENTICATION,
        "source_authentication": SOURCE_AUTHENTICATION,
        "raw_fallback_used": False,
        "rco_clearance_inferred": False,
        "rco_events_excluded_by_policy": True,
        "status": "FOUND" if verified_hits else "NOT_FOUND",
        "reader_lane": reader_lane,
        "reader_scope": reader_scope,
        "policy_sha256": policy.policy_sha256(),
        "coverage": {
            "source_identity": anchor.source_identity,
            "generation": anchor.generation,
            "covered_end_offset": anchor.boundary_offset,
            "total_bytes": total_bytes,
            "uncovered_tail_bytes": uncovered_tail,
            "reference_time_utc": ref_iso,
            "min_eligible_age_seconds": min_age,
            "indexed_authors": sorted(policy.source_authors),
            "effective_authors": sorted(effective_authors),
            # Every eligible matching row of the covered prefix was counted above.
            **_result_limits(
                negative_basis=NEGATIVE_BASIS_FULL_SCAN, max_results=limit, returned=len(verified_hits),
                more_matches="YES" if len(scored_spans) > limit else "NO",
                candidate_scan="NOT_APPLICABLE"),
        },
        "results": verified_hits,
    }


def _validate_candidate_envelope(
    envelope: Any,
    *,
    anchor: SourceAnchor,
    policy_sha: str,
) -> tuple[list[tuple[int, int | None]], bool]:
    if type(envelope) is not dict:
        raise FilteredDirectRefused("candidate_envelope_invalid")
    keys = set(envelope)
    if not (_CANDIDATE_ENVELOPE_REQUIRED_KEYS <= keys <= (_CANDIDATE_ENVELOPE_REQUIRED_KEYS | _CANDIDATE_ENVELOPE_OPTIONAL_KEYS)):
        raise FilteredDirectRefused("candidate_envelope_keys_invalid")
    if type(envelope["schema"]) is not str or envelope["schema"] != SCHEMA_CANDIDATES:
        raise FilteredDirectRefused("candidate_envelope_invalid")
    if type(envelope["authority"]) is not str or envelope["authority"] != AUTHORITY:
        raise FilteredDirectRefused("candidate_envelope_invalid")
    state = envelope["index_state"]
    if type(state) is not str or state not in VALID_INDEX_STATES:
        raise FilteredDirectRefused("index_state_unknown")
    if state != "READY":
        raise FilteredDirectRefused("index_not_ready_" + state.lower())
    if (
        type(envelope["source_identity"]) is not str
        or type(envelope["generation"]) is not str
        or envelope["source_identity"] != anchor.source_identity
        or envelope["generation"] != anchor.generation
    ):
        raise FilteredDirectRefused("candidate_source_mismatch")
    indexed_end = envelope["indexed_end_offset"]
    if type(indexed_end) is not int or indexed_end != anchor.boundary_offset:
        raise FilteredDirectRefused("candidate_boundary_mismatch")
    if type(envelope["policy_sha256"]) is not str or not hmac.compare_digest(envelope["policy_sha256"], policy_sha):
        raise FilteredDirectRefused("candidate_policy_mismatch")
    if "boundary_sha256" in envelope:
        idx_sha = envelope["boundary_sha256"]
        if type(idx_sha) is not str or not _HEX64_RE.fullmatch(idx_sha):
            raise FilteredDirectRefused("candidate_boundary_mismatch")
        if not hmac.compare_digest(idx_sha, anchor.boundary_sha256):
            raise FilteredDirectRefused("candidate_boundary_mismatch")
    proposals_truncated: bool | None = None
    if "proposals_truncated" in envelope:
        raw_trunc = envelope["proposals_truncated"]
        if type(raw_trunc) is not bool:
            raise FilteredDirectRefused("candidate_envelope_invalid")
        proposals_truncated = raw_trunc

    raw_candidates = envelope["candidates"]
    if type(raw_candidates) is not list or len(raw_candidates) > MAX_CANDIDATE_PROPOSALS:
        raise FilteredDirectRefused("candidate_list_invalid")
    spans: list[tuple[int, int | None]] = []
    seen_lengths: dict[int, int | None] = {}
    for item in raw_candidates:
        if type(item) is not dict:
            raise FilteredDirectRefused("candidate_item_keys_invalid")
        item_keys = set(item)
        if item_keys == _CANDIDATE_ITEM_OFFSET_ONLY_KEYS:
            offset = item["source_offset"]
            length: int | None = None
            if type(offset) is not int or offset < 0 or offset >= anchor.boundary_offset:
                raise FilteredDirectRefused("candidate_span_invalid")
        elif item_keys == _CANDIDATE_ITEM_SPAN_KEYS:
            offset = item["source_offset"]
            length = item["source_length"]
            if (
                type(offset) is not int
                or type(length) is not int
                or offset < 0
                or length <= 0
                or length > MAX_ROW_BYTES
                or offset + length > anchor.boundary_offset
            ):
                raise FilteredDirectRefused("candidate_span_invalid")
        else:
            # Strictly offset-only: forbids rank_score, content, agent, task_id, etc.
            raise FilteredDirectRefused("candidate_item_keys_invalid")
        if offset in seen_lengths:
            if seen_lengths[offset] != length:
                raise FilteredDirectRefused("candidate_span_invalid")
            continue
        seen_lengths[offset] = length
        spans.append((offset, length))
    # Fail closed if proposals were explicitly truncated or hit the 32-proposal
    # cap without an explicit completeness assertion (proposals_truncated=False).
    scan_truncated = (
        proposals_truncated is True
        or (proposals_truncated is None and len(raw_candidates) >= MAX_CANDIDATE_PROPOSALS)
    )
    return spans, scan_truncated


def verify_candidate_offsets(
    *,
    source_path: Path,
    anchor: SourceAnchor,
    policy: FilteredDirectPolicy,
    reader_lane: str,
    reader_scope: str,
    offsets: Iterable[int],
    reference_time_utc: datetime | str,
    min_eligible_age_seconds: int = MIN_ELIGIBLE_AGE_SECONDS,
    max_results: int = MAX_SELECTED_ROWS,
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
    synthetic_only: bool = True,
    query: str | None = None,
) -> dict[str, Any]:
    """Verify bare integer byte offsets (e.g. from ``wd_mind_fts_candidates.py``).

    Wraps bare offsets into a strict ``wd.mind-candidate-offsets.v1`` envelope
    and delegates to ``verify_candidates`` using the caller's independent
    ``SourceAnchor`` and deterministic ``reference_time_utc`` (no ``rank_score``,
    no raw content, 1..3 verified rows).
    """
    if not isinstance(anchor, SourceAnchor):
        raise FilteredDirectRefused("anchor_invalid")
    if not isinstance(policy, FilteredDirectPolicy):
        raise FilteredDirectRefused("policy_invalid")
    if isinstance(offsets, (str, bytes, bytearray)):
        raise FilteredDirectRefused("candidate_list_invalid")
    offset_list = list(islice(offsets, MAX_CANDIDATE_PROPOSALS + 1))
    if len(offset_list) > MAX_CANDIDATE_PROPOSALS:
        raise FilteredDirectRefused("candidate_list_invalid")
    items: list[dict[str, int]] = []
    for offset in offset_list:
        if type(offset) is not int or offset < 0:
            raise FilteredDirectRefused("candidate_span_invalid")
        items.append({"source_offset": offset})
    envelope = {
        "schema": SCHEMA_CANDIDATES,
        "authority": AUTHORITY,
        "source_identity": anchor.source_identity,
        "generation": anchor.generation,
        "indexed_end_offset": anchor.boundary_offset,
        "policy_sha256": policy.policy_sha256(),
        "index_state": "READY",
        "candidates": items,
    }
    return verify_candidates(
        source_path=source_path,
        anchor=anchor,
        policy=policy,
        reader_lane=reader_lane,
        reader_scope=reader_scope,
        candidate_envelope=envelope,
        reference_time_utc=reference_time_utc,
        min_eligible_age_seconds=min_eligible_age_seconds,
        max_results=max_results,
        max_source_bytes=max_source_bytes,
        synthetic_only=synthetic_only,
        query=query,
    )


def verify_candidates(
    *,
    source_path: Path,
    anchor: SourceAnchor,
    policy: FilteredDirectPolicy,
    reader_lane: str,
    reader_scope: str,
    candidate_envelope: Mapping[str, Any],
    reference_time_utc: datetime | str,
    min_eligible_age_seconds: int = MIN_ELIGIBLE_AGE_SECONDS,
    max_results: int = MAX_SELECTED_ROWS,
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
    synthetic_only: bool = True,
    query: str | None = None,
) -> dict[str, Any]:
    """Verify untrusted offset-only candidate proposals against a caller-anchored source.

    Source integrity NEVER relies on an index-supplied digest alone: ``anchor``
    is verified directly against ``source_path`` bytes ``[0..anchor.boundary_offset]``
    in a single open-handle read. Candidate proposals (<=32) are examined in
    order directly from those verified prefix bytes (zero file reopen), applying
    policy eligibility (author/scope, in-prefix + tail withdrawals, RCO/secret/
    quarantine, and 60s quarantine age) and optional direct query-term recheck
    (preserving accents and hyphens) *before* enforcing the 1..3 result cap.
    Never claims ``NOT_FOUND`` when an incomplete/truncated candidate scan or an
    unindexable punctuation-only query token leaves absence unproven: raises
    ``FilteredDirectRefused("candidate_scan_incomplete")`` fail-closed instead
    (zero raw fallback).
    """
    if not isinstance(policy, FilteredDirectPolicy):
        raise FilteredDirectRefused("policy_invalid")
    reference_ns, ref_iso = _parse_utc_timestamp(reference_time_utc, "reference_time_invalid")
    min_age = _validate_min_eligible_age(min_eligible_age_seconds)
    limit = _validate_max_results(max_results)
    token_matchers: tuple[re.Pattern[str], ...] | None = None
    unindexable_query_token = False
    if query is not None:
        folded_query, query_tokens = _tokenize_query(query)
        token_matchers = _compile_query_matchers(query_tokens)
        unindexable_query_token = (
            any(not any(ch.isalnum() for ch in tok) for tok in query_tokens)
            or any(
                ord(ch) > 0xFFFF
                or (unicodedata.category(ch).startswith("M") and not (0x0300 <= ord(ch) <= 0x036F))
                for ch in folded_query
            )
        )
    policy_sha = policy.policy_sha256()
    effective_authors = policy.authorize_reader(reader_lane, reader_scope)
    path = _assert_plain_synthetic_file(source_path, synthetic_only=synthetic_only)
    prefix, tail, total_bytes = _verify_anchor_snapshot(path, anchor, max_source_bytes)
    uncovered_tail = total_bytes - anchor.boundary_offset

    candidate_spans, scan_truncated = _validate_candidate_envelope(
        candidate_envelope,
        anchor=anchor,
        policy_sha=policy_sha,
    )

    # Identical fail-closed in-prefix + tail withdrawal extraction as direct search,
    # even when malicious candidate offsets target an in-prefix withdrawn row.
    _, all_withdrawals = _parse_prefix_and_all_withdrawals(prefix, tail)

    if not effective_authors:
        return {
            "schema": SCHEMA_RESULT,
            "mode": "verified_candidates",
            "authority": AUTHORITY,
            "sender_authentication": SENDER_AUTHENTICATION,
            "source_authentication": SOURCE_AUTHENTICATION,
            "raw_fallback_used": False,
            "rco_clearance_inferred": False,
            "rco_events_excluded_by_policy": True,
            "status": "OUT_OF_SCOPE",
            "reader_lane": reader_lane,
            "reader_scope": reader_scope,
            "policy_sha256": policy_sha,
            "coverage": {
                "source_identity": anchor.source_identity,
                "generation": anchor.generation,
                "covered_end_offset": anchor.boundary_offset,
                "total_bytes": total_bytes,
                "uncovered_tail_bytes": uncovered_tail,
                "reference_time_utc": ref_iso,
                "min_eligible_age_seconds": min_age,
                "indexed_authors": sorted(policy.source_authors),
                "effective_authors": [],
                **_result_limits(
                    negative_basis=LIMITS_NOT_EVALUATED, max_results=limit, returned=0,
                    more_matches=LIMITS_NOT_EVALUATED, candidate_scan=LIMITS_NOT_EVALUATED),
            },
            "results": [],
        }

    # Examine up to 32 proposals in order on verified prefix bytes and apply the
    # strict 1..3 result cap AFTER eligibility and direct query-term verification.
    verified_hits = _canonical_reverify_selected_offsets(
        prefix,
        candidate_spans,
        policy=policy,
        effective_authors=effective_authors,
        reference_ns=reference_ns,
        min_eligible_age_seconds=min_age,
        extra_withdrawn_refs=all_withdrawals,
        strict_eligibility=False,
        max_verified=limit,
        token_matchers=token_matchers,
    )
    candidates_incomplete = bool(scan_truncated or unindexable_query_token)
    if not verified_hits and candidates_incomplete:
        raise FilteredDirectRefused("candidate_scan_incomplete")

    return {
        "schema": SCHEMA_RESULT,
        "mode": "verified_candidates",
        "authority": AUTHORITY,
        "sender_authentication": SENDER_AUTHENTICATION,
        "source_authentication": SOURCE_AUTHENTICATION,
        "raw_fallback_used": False,
        "rco_clearance_inferred": False,
        "rco_events_excluded_by_policy": True,
        "status": "FOUND" if verified_hits else "NOT_FOUND",
        "reader_lane": reader_lane,
        "reader_scope": reader_scope,
        "policy_sha256": policy_sha,
        "coverage": {
            "source_identity": anchor.source_identity,
            "generation": anchor.generation,
            "covered_end_offset": anchor.boundary_offset,
            "total_bytes": total_bytes,
            "uncovered_tail_bytes": uncovered_tail,
            "reference_time_utc": ref_iso,
            "min_eligible_age_seconds": min_age,
            "indexed_authors": sorted(policy.source_authors),
            "effective_authors": sorted(effective_authors),
            # Only proposed candidates were verified: a NOT_FOUND here is not a
            # statement about the source, and a cut list is said, never hidden.
            **_result_limits(
                negative_basis=NEGATIVE_BASIS_CANDIDATES, max_results=limit, returned=len(verified_hits),
                more_matches=("NONE_AMONG_CANDIDATES"
                              if len(verified_hits) < limit and not candidates_incomplete else "UNKNOWN"),
                candidate_scan="INCOMPLETE" if candidates_incomplete else "COMPLETE"),
        },
        "results": verified_hits,
    }
