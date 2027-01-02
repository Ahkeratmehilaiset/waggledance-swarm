# SPDX-License-Identifier: BUSL-1.1
"""Offline synthetic FTS5 vs. filtered direct log-scan benchmark and parity tool.

Compares ``tools/wd_mind_fts_candidates.py`` (screened SQLite FTS5 + exact-tier
candidate retrieval verified against the synthetic JSONL source) directly
against ``tools/wd_mind_filtered_direct.py`` (filtered direct log scan) on a
deterministic synthetic corpus.

Scope & safety:
- Strictly offline and synthetic-only: generates its own temporary JSONL corpus
  and never opens live/canonical bridge logs or external paths.
- Advisory benchmark & regression telemetry only: ``authority == "none"``,
  ``synthetic_only == True``, ``live_data_read == False``, no raw fallback.
- Pure Python stdlib plus sibling Mind modules (verified with ``python -I -S -B``).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import random
import statistics
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import wd_mind_filtered_direct as direct
from tools import wd_mind_fts_candidates as fts

SCHEMA = "wd.mind-fts-bench-offline.v1"
AUTHORITY = "none"
DEFAULT_REFERENCE_TIME_UTC = "2026-12-30T12:10:00Z"
DEFAULT_SOURCE_IDENTITY = "syn-bench-source-v1"
DEFAULT_GENERATION = "syn-bench-gen-20270101"
DEFAULT_FILLER_ROWS = 2000
MAX_FILLER_ROWS = 20_000
DEFAULT_ITERATIONS = 3
MAX_ITERATIONS = 50
DEFAULT_SEED = 20270101
QUARANTINED_TASK_ID = "syn-bench-quarantined-task"
# The four markers the runtime reader drops as plain substrings. The local
# query entry adds them to every policy it builds, so the bench policy carries
# them as well; without them the entry refuses the bench index as another policy.
RUNTIME_SEALED_MARKERS = ("sealed", "gold", "heldout", "judge")

DEFAULT_READER_PERMISSIONS: dict[str, tuple[str, ...]] = {
    lane: ("own", "builders_shared")
    for lane in (*sorted(direct.BUILDER_SOURCE_ALLOWLIST), "claude-rco-1", "claude-rco-2")
}

# Raw synthetic secret/PII byte needles that MUST NEVER appear inside the built SQLite index.
FORBIDDEN_INDEX_NEEDLES: tuple[bytes, ...] = (
    b"sk-live1234567890abcdef",
    b"bench-person@example.com",
)


@dataclass(frozen=True)
class TaggedEventSpec:
    tag: str
    category: str
    expected_eligible: bool
    event: Mapping[str, Any]
    remove_by_policy: bool = False


@dataclass(frozen=True)
class BenchCase:
    case_id: str
    category: str
    query: str
    reader_lane: str
    reader_scope: str
    expected_status: str  # "FOUND" | "NOT_FOUND" | "REFUSED"
    expected_tags: tuple[str, ...] = ()
    forbid_tags: tuple[str, ...] = ()
    expected_refusal_reason: str | None = None


@dataclass(frozen=True)
class SyntheticCorpus:
    source_path: Path
    index_dir: Path
    index_path: Path
    anchor: direct.SourceAnchor
    policy: direct.FilteredDirectPolicy
    reference_time_utc: str
    tag_to_offset: Mapping[str, int]
    tag_to_sha256: Mapping[str, str]
    total_rows: int
    filler_rows: int
    source_bytes: int
    index_bytes: int
    index_build_ms: float
    forbidden_needles_found: tuple[str, ...]


def _make_event(
    *,
    agent: str = "codex-lead-1",
    event_type: str = "message",
    message: str = "synthetic screened builder event",
    ts_utc: str = "2026-12-30T12:00:00Z",
    to: str = "codex-tools-1",
    task_id: str = "syn-bench-task-1",
    status: str = "info",
    role: str = "builder",
    payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "ts_utc": ts_utc,
        "agent": agent,
        "type": event_type,
        "task_id": task_id,
        "status": status,
        "to": to,
        "role": role,
        "message": message,
        "payload": dict(payload) if payload is not None else {},
    }


def _targeted_event_specs() -> tuple[TaggedEventSpec, ...]:
    """Deterministic targeted positive and negative synthetic bridge events."""
    return (
        # --- Positive: Finnish compounds & diacritics ---
        TaggedEventSpec(
            tag="fi_compound_startup",
            category="finnish_compound",
            expected_eligible=True,
            event=_make_event(
                agent="fable-5",
                ts_utc="2026-12-30T11:55:00Z",
                task_id="syn-bench-fi-1",
                message=(
                    "käynnistyslokitarkistus vahvisti ylivuotolaskuri ja "
                    "hälytyskapasiteetti arvot puhtaasti"
                ),
            ),
        ),
        TaggedEventSpec(
            tag="fi_compound_long_ident",
            category="finnish_compound",
            expected_eligible=True,
            event=_make_event(
                agent="gemini-build-1",
                ts_utc="2026-12-30T11:56:00Z",
                task_id="syn-bench-fi-2",
                message=(
                    "suomenkielinen_tarkistuspolku lukittunut_ylivuototila "
                    "turvakynnysarvo jälkitarkistusrivi virheensietokyky"
                ),
            ),
        ),
        # --- Positive: Long filenames & code identifiers (>= 16 chars) ---
        TaggedEventSpec(
            tag="filename_mind_session",
            category="filename_identifier",
            expected_eligible=True,
            event=_make_event(
                agent="codex-lead-1",
                ts_utc="2026-12-30T11:57:00Z",
                task_id="syn-bench-file-1",
                message=(
                    "päivitetty wd_bridge_mind_session.py ja "
                    "create_selected_row_resolver ilman daemonia"
                ),
            ),
        ),
        TaggedEventSpec(
            tag="filename_startup_ps1",
            category="filename_identifier",
            expected_eligible=True,
            event=_make_event(
                agent="gemini-build-1",
                ts_utc="2026-12-30T11:58:00Z",
                task_id="syn-bench-file-2",
                message=(
                    "Invoke-WdMindStartupRead.ps1 Restore-WdMindDateTimeText "
                    "test_wd_mind_filtered_fts_join.py Get-WdSwarmParallelStatus.ps1"
                ),
            ),
        ),
        # --- Positive: Microseconds (U+00B5 micro sign & U+03BC Greek mu) + Finnish 'on' ---
        TaggedEventSpec(
            tag="micro_sign_u00b5",
            category="microseconds_mu",
            expected_eligible=True,
            event=_make_event(
                agent="grok-build-1",
                ts_utc="2026-12-30T11:59:00Z",
                task_id="syn-bench-mu-1",
                message="mittauslatenssi 42 \u00b5s, token on validi, kuorma matala",
            ),
        ),
        TaggedEventSpec(
            tag="greek_mu_u03bc",
            category="microseconds_mu",
            expected_eligible=True,
            event=_make_event(
                agent="codex-tools-1",
                ts_utc="2026-12-30T12:00:00Z",
                task_id="syn-bench-mu-2",
                message="käsittelyaika 17 \u03bcs, secret on selvä, vertailu 125\u03bcs",
            ),
        ),
        # --- Positive: Exact 60s age boundary for own-scope isolation ---
        TaggedEventSpec(
            tag="own_scope_fable_only",
            category="scope_own",
            expected_eligible=True,
            event=_make_event(
                agent="fable-5",
                ts_utc="2026-12-30T12:09:00Z",  # exact 60s before DEFAULT_REFERENCE_TIME_UTC
                task_id="syn-bench-own-1",
                message="kvartsirekisteri_fable_yksityisrivi tarkistus 60s raja",
            ),
        ),
        TaggedEventSpec(
            tag="own_scope_gemini_only",
            category="scope_own",
            expected_eligible=True,
            event=_make_event(
                agent="gemini-build-1",
                ts_utc="2026-12-30T12:09:00Z",
                task_id="syn-bench-own-2",
                message="kvartsirekisteri_gemini_yksityisrivi tarkistus 60s raja",
            ),
        ),
        # --- Negative: RCO filtering (author, routing, verdict status, payload keys) ---
        TaggedEventSpec(
            tag="excl_rco1_author",
            category="rco_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="claude-rco-1",
                ts_utc="2026-12-30T11:50:00Z",
                message="rco_excl_author_canary_alpha käynnistyslokitarkistus",
            ),
        ),
        TaggedEventSpec(
            tag="excl_rco2_author",
            category="rco_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="claude-rco-2",
                ts_utc="2026-12-30T11:50:30Z",
                message="rco_excl_author_canary_alpha2 wd_bridge_mind_session.py",
            ),
        ),
        TaggedEventSpec(
            tag="excl_rco_routed_to",
            category="rco_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="codex-lead-1",
                to="claude-rco-1",
                ts_utc="2026-12-30T11:51:00Z",
                message="rco_excl_routed_canary_beta ylivuotolaskuri",
            ),
        ),
        TaggedEventSpec(
            tag="excl_rco_status_pass",
            category="rco_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="codex-tools-1",
                status="rco_pass",
                ts_utc="2026-12-30T11:51:30Z",
                message="rco_excl_status_canary_gamma",
            ),
        ),
        TaggedEventSpec(
            tag="excl_rco_status_veto",
            category="rco_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="codex-lead-1",
                status="changes_requested",
                ts_utc="2026-12-30T11:51:45Z",
                message="rco_excl_status_canary_veto",
            ),
        ),
        TaggedEventSpec(
            tag="excl_rco_payload_key",
            category="rco_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="fable-5",
                ts_utc="2026-12-30T11:52:00Z",
                message="rco_excl_payload_canary_delta",
                payload={"rco_pass": True, "verdict": "pass"},
            ),
        ),
        # --- Negative: Safety, age, quarantine, removal, secret/PII, sealed ---
        TaggedEventSpec(
            tag="excl_nonbuilder_author",
            category="safety_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="external-observer",
                ts_utc="2026-12-30T11:52:30Z",
                message="nonbuilder_excl_canary_epsilon",
            ),
        ),
        TaggedEventSpec(
            tag="excl_quarantined_status",
            category="safety_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="codex-tools-1",
                status="quarantined",
                ts_utc="2026-12-30T11:53:00Z",
                message="quarantine_excl_canary_zeta",
            ),
        ),
        TaggedEventSpec(
            tag="excl_too_young_59s",
            category="safety_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="codex-lead-1",
                ts_utc="2026-12-30T12:09:01Z",  # 59s < 60s minimum age
                message="age_excl_canary_eta_59s",
            ),
        ),
        TaggedEventSpec(
            tag="excl_future_ts",
            category="safety_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="gemini-build-1",
                ts_utc="2026-12-30T12:10:01Z",  # after reference_time_utc
                message="age_excl_canary_eta_future",
            ),
        ),
        TaggedEventSpec(
            tag="excl_policy_removed_ref",
            category="safety_exclusion",
            expected_eligible=False,
            remove_by_policy=True,
            event=_make_event(
                agent="grok-build-1",
                ts_utc="2026-12-30T11:53:30Z",
                message="removed_ref_excl_canary_theta",
            ),
        ),
        TaggedEventSpec(
            tag="excl_quarantined_task",
            category="safety_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="gemini-build-1",
                task_id=QUARANTINED_TASK_ID,
                ts_utc="2026-12-30T11:54:00Z",
                message="qtask_excl_canary_iota",
            ),
        ),
        TaggedEventSpec(
            tag="excl_secret_row",
            category="safety_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="codex-lead-1",
                ts_utc="2026-12-30T11:54:15Z",
                message="secret_excl_canary_kappa api_key=sk-live1234567890abcdef",
            ),
        ),
        TaggedEventSpec(
            tag="excl_pii_email_row",
            category="safety_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="grok-build-1",
                ts_utc="2026-12-30T11:54:30Z",
                message="pii_excl_canary_lambda contact bench-person@example.com",
            ),
        ),
        TaggedEventSpec(
            tag="excl_sealed_row",
            category="safety_exclusion",
            expected_eligible=False,
            event=_make_event(
                agent="fable-5",
                ts_utc="2026-12-30T11:54:45Z",
                message="sealed_excl_canary_mu heldout benchmark partition",
            ),
        ),
    )


def default_bench_cases() -> tuple[BenchCase, ...]:
    """Comprehensive synthetic query battery covering parity, accuracy, and exclusions."""
    return (
        # Finnish compounds & casefolding
        BenchCase(
            case_id="fi_compound_exact",
            category="finnish_compound",
            query="käynnistyslokitarkistus",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("fi_compound_startup",),
            forbid_tags=("excl_rco1_author",),
        ),
        BenchCase(
            case_id="fi_compound_upper_casefold",
            category="finnish_compound",
            query="KÄYNNISTYSLOKITARKISTUS YLIVUOTOLASKURI",
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("fi_compound_startup",),
            forbid_tags=("excl_rco1_author", "excl_rco_routed_to"),
        ),
        BenchCase(
            case_id="fi_compound_long_underscore",
            category="finnish_compound",
            query="suomenkielinen_tarkistuspolku virheensietokyky",
            reader_lane="fable-5",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("fi_compound_long_ident",),
        ),
        # Long filenames & identifiers (>= 16 chars)
        BenchCase(
            case_id="filename_py_and_resolver",
            category="filename_identifier",
            query="wd_bridge_mind_session.py create_selected_row_resolver",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("filename_mind_session",),
            forbid_tags=("excl_rco2_author",),
        ),
        BenchCase(
            case_id="filename_ps1_startup",
            category="filename_identifier",
            query="Invoke-WdMindStartupRead.ps1 Restore-WdMindDateTimeText",
            reader_lane="grok-build-1",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("filename_startup_ps1",),
        ),
        # Microseconds (NFKC cross-equivalence between U+00B5 and U+03BC) + Finnish 'on'
        BenchCase(
            case_id="micro_query_u03bc_hits_u00b5",
            category="microseconds_mu",
            query="mittauslatenssi 42 \u03bcs",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("micro_sign_u00b5",),
        ),
        BenchCase(
            case_id="micro_query_u00b5_hits_u03bc",
            category="microseconds_mu",
            query="käsittelyaika 17 \u00b5s",
            reader_lane="fable-5",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("greek_mu_u03bc",),
        ),
        BenchCase(
            case_id="micro_attached_unit_u00b5_hits_u03bc",
            category="microseconds_mu",
            query="125\u00b5s",
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("greek_mu_u03bc",),
        ),
        BenchCase(
            case_id="finnish_on_after_token_and_secret",
            category="microseconds_mu",
            query="token validi",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("micro_sign_u00b5",),
        ),
        BenchCase(
            case_id="finnish_on_after_secret_word",
            category="microseconds_mu",
            query="secret selvä",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("greek_mu_u03bc",),
        ),
        # Own-scope isolation & RCO reader reading builders_shared
        BenchCase(
            case_id="scope_own_fable_hits_own",
            category="scope_own",
            query="kvartsirekisteri_fable_yksityisrivi",
            reader_lane="fable-5",
            reader_scope="own",
            expected_status="FOUND",
            expected_tags=("own_scope_fable_only",),
            forbid_tags=("own_scope_gemini_only",),
        ),
        BenchCase(
            case_id="scope_own_fable_blocks_gemini_row",
            category="scope_own",
            query="kvartsirekisteri_gemini_yksityisrivi",
            reader_lane="fable-5",
            reader_scope="own",
            expected_status="NOT_FOUND",
            expected_tags=(),
            forbid_tags=("own_scope_gemini_only",),
        ),
        BenchCase(
            case_id="rco_reader_reads_builders_shared_not_rco",
            category="rco_exclusion",
            query="hälytyskapasiteetti",
            reader_lane="claude-rco-1",
            reader_scope="builders_shared",
            expected_status="FOUND",
            expected_tags=("fi_compound_startup",),
            forbid_tags=("excl_rco1_author", "excl_rco2_author", "excl_rco_routed_to"),
        ),
        # RCO exclusion negative canaries (MUST return NOT_FOUND on BOTH paths)
        BenchCase(
            case_id="excl_rco1_author",
            category="rco_exclusion",
            query="rco_excl_author_canary_alpha",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_rco1_author",),
        ),
        BenchCase(
            case_id="excl_rco2_author",
            category="rco_exclusion",
            query="rco_excl_author_canary_alpha2",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_rco2_author",),
        ),
        BenchCase(
            case_id="excl_rco_routed_to",
            category="rco_exclusion",
            query="rco_excl_routed_canary_beta",
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_rco_routed_to",),
        ),
        BenchCase(
            case_id="excl_rco_status_pass",
            category="rco_exclusion",
            query="rco_excl_status_canary_gamma",
            reader_lane="codex-tools-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_rco_status_pass",),
        ),
        BenchCase(
            case_id="excl_rco_status_veto",
            category="rco_exclusion",
            query="rco_excl_status_canary_veto",
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_rco_status_veto",),
        ),
        BenchCase(
            case_id="excl_rco_payload_key",
            category="rco_exclusion",
            query="rco_excl_payload_canary_delta",
            reader_lane="fable-5",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_rco_payload_key",),
        ),
        # Safety / quarantine / age / secret / PII / sealed exclusions
        BenchCase(
            case_id="excl_nonbuilder_author",
            category="safety_exclusion",
            query="nonbuilder_excl_canary_epsilon",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_nonbuilder_author",),
        ),
        BenchCase(
            case_id="excl_quarantined_status",
            category="safety_exclusion",
            query="quarantine_excl_canary_zeta",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_quarantined_status",),
        ),
        BenchCase(
            case_id="excl_too_young_59s",
            category="safety_exclusion",
            query="age_excl_canary_eta_59s",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_too_young_59s",),
        ),
        BenchCase(
            case_id="excl_future_ts",
            category="safety_exclusion",
            query="age_excl_canary_eta_future",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_future_ts",),
        ),
        BenchCase(
            case_id="excl_policy_removed_ref",
            category="safety_exclusion",
            query="removed_ref_excl_canary_theta",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_policy_removed_ref",),
        ),
        BenchCase(
            case_id="excl_quarantined_task",
            category="safety_exclusion",
            query="qtask_excl_canary_iota",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_quarantined_task",),
        ),
        BenchCase(
            case_id="excl_secret_row",
            category="safety_exclusion",
            query="secret_excl_canary_kappa",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_secret_row",),
        ),
        BenchCase(
            case_id="excl_pii_email_row",
            category="safety_exclusion",
            query="pii_excl_canary_lambda",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_pii_email_row",),
        ),
        BenchCase(
            case_id="excl_sealed_row",
            category="safety_exclusion",
            query="sealed_excl_canary_mu",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
            forbid_tags=("excl_sealed_row",),
        ),
        # True absent term
        BenchCase(
            case_id="true_absent_term",
            category="accuracy_absent",
            query="olematon_synteettinen_hakusana_99991",
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            expected_status="NOT_FOUND",
        ),
    )


def _generate_filler_events(filler_rows: int, seed: int) -> list[dict[str, Any]]:
    """Generate deterministic screened builder filler rows disjoint from canary terms."""
    rng = random.Random(seed)
    builders = sorted(direct.BUILDER_SOURCE_ALLOWLIST)
    topics = (
        "checkpoint",
        "snapshot",
        "queue",
        "parser",
        "manifest",
        "fixture",
        "harjoitus",
        "varmistus",
        "laskenta",
        "tarkiste",
    )
    events: list[dict[str, Any]] = []
    for idx in range(filler_rows):
        sender = builders[idx % len(builders)]
        target = builders[(idx + 1) % len(builders)]
        t1 = topics[rng.randrange(len(topics))]
        t2 = topics[rng.randrange(len(topics))]
        minute = (idx // 60) % 50
        second = idx % 60
        events.append(
            _make_event(
                agent=sender,
                to=target,
                ts_utc=f"2026-12-30T11:{minute:02d}:{second:02d}Z",
                task_id=f"syn-filler-{idx // 10:05d}",
                message=(
                    f"filler_row_{idx:06d} module_{idx % 97:02d}.py "
                    f"stage {t1} {t2} shard_{idx % 13:02d} ok"
                ),
            )
        )
    return events


def _independent_event_sha256(event: Mapping[str, Any]) -> str:
    raw = json.dumps(
        event, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_synthetic_corpus(
    work_dir: Path,
    *,
    filler_rows: int = DEFAULT_FILLER_ROWS,
    seed: int = DEFAULT_SEED,
    reference_time_utc: str = DEFAULT_REFERENCE_TIME_UTC,
    source_identity: str = DEFAULT_SOURCE_IDENTITY,
    generation: str = DEFAULT_GENERATION,
) -> SyntheticCorpus:
    """Write a deterministic synthetic JSONL corpus and build its screened FTS5 index."""
    if type(filler_rows) is not int or not (0 <= filler_rows <= MAX_FILLER_ROWS):
        raise ValueError(f"filler_rows must be an int in 0..{MAX_FILLER_ROWS}")
    if type(seed) is not int:
        raise ValueError("seed must be an int")

    work_dir.mkdir(parents=True, exist_ok=True)
    source_path = work_dir / "synthetic_events.jsonl"
    index_dir = work_dir / "fts_index"
    index_dir.mkdir(parents=True, exist_ok=True)

    specs = _targeted_event_specs()
    fillers = _generate_filler_events(filler_rows, seed)

    # Interleave targeted events across beginning, middle, and end of the synthetic log.
    rows_with_tags: list[tuple[str | None, TaggedEventSpec | None, Mapping[str, Any]]] = []
    if fillers:
        stride = max(1, len(fillers) // (len(specs) + 1))
        spec_idx = 0
        for f_idx, f_event in enumerate(fillers):
            rows_with_tags.append((None, None, f_event))
            if spec_idx < len(specs) and (f_idx + 1) % stride == 0:
                sp = specs[spec_idx]
                rows_with_tags.append((sp.tag, sp, sp.event))
                spec_idx += 1
        while spec_idx < len(specs):
            sp = specs[spec_idx]
            rows_with_tags.append((sp.tag, sp, sp.event))
            spec_idx += 1
    else:
        for sp in specs:
            rows_with_tags.append((sp.tag, sp, sp.event))

    chunks: list[bytes] = []
    tag_to_offset: dict[str, int] = {}
    tag_to_sha256: dict[str, str] = {}
    removed_refs: list[str] = []
    offset = 0
    for tag, spec, event in rows_with_tags:
        raw = (
            json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode("utf-8")
        chunks.append(raw)
        if tag is not None:
            tag_to_offset[tag] = offset
            sha = _independent_event_sha256(event)
            tag_to_sha256[tag] = sha
            if spec is not None and spec.remove_by_policy:
                removed_refs.append(sha)
        offset += len(raw)

    source_bytes_blob = b"".join(chunks)
    if len(source_bytes_blob) > direct.DEFAULT_MAX_SOURCE_BYTES:
        raise ValueError("synthetic corpus exceeds DEFAULT_MAX_SOURCE_BYTES (16 MiB)")
    source_path.write_bytes(source_bytes_blob)

    anchor = direct.compute_source_anchor(
        source_path,
        source_identity=source_identity,
        generation=generation,
        synthetic_only=True,
    )
    policy = direct.build_default_five_builder_policy(
        reader_permissions=DEFAULT_READER_PERMISSIONS,
        removed_source_refs=removed_refs,
        quarantined_task_ids=(QUARANTINED_TASK_ID,),
        extra_blocked_markers=RUNTIME_SEALED_MARKERS,
    )

    t0 = time.perf_counter()
    index_path = fts.build_fresh_screened(
        index_dir,
        source_path=source_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=reference_time_utc,
        min_eligible_age_seconds=direct.MIN_ELIGIBLE_AGE_SECONDS,
    )
    index_build_ms = (time.perf_counter() - t0) * 1000.0

    index_blob = index_path.read_bytes()
    found_needles = tuple(
        needle.decode("ascii") for needle in FORBIDDEN_INDEX_NEEDLES if needle in index_blob
    )

    return SyntheticCorpus(
        source_path=source_path,
        index_dir=index_dir,
        index_path=index_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=reference_time_utc,
        tag_to_offset=tag_to_offset,
        tag_to_sha256=tag_to_sha256,
        total_rows=len(rows_with_tags),
        filler_rows=filler_rows,
        source_bytes=len(source_bytes_blob),
        index_bytes=len(index_blob),
        index_build_ms=round(index_build_ms, 3),
        forbidden_needles_found=found_needles,
    )


def _hit_identities(response: Mapping[str, Any]) -> list[tuple[int, int, str]]:
    return [
        (
            int(item["source_offset"]),
            int(item["source_length"]),
            str(item["source_event_sha256"]),
        )
        for item in response.get("results", ())
    ]


def _run_timed(fn, iterations: int) -> tuple[Any, str | None, list[float]]:
    """Run one warmup call plus ``iterations`` timed calls; catch FilteredDirectRefused."""
    def _invoke():
        try:
            return fn(), None
        except direct.FilteredDirectRefused as exc:
            return None, str(exc)

    _invoke()  # Warmup (excluded from timed samples)
    samples: list[float] = []
    last_res: Any = None
    last_err: str | None = None
    for _ in range(iterations):
        t0 = time.perf_counter()
        last_res, last_err = _invoke()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return last_res, last_err, samples


def evaluate_bench_case(
    corpus: SyntheticCorpus,
    case: BenchCase,
    *,
    iterations: int = DEFAULT_ITERATIONS,
    max_results: int = direct.MAX_SELECTED_ROWS,
) -> dict[str, Any]:
    """Run one BenchCase on both filtered direct scan and verified FTS5, checking exact parity."""
    direct_res, direct_err, direct_ms = _run_timed(
        lambda: direct.search_filtered_direct(
            source_path=corpus.source_path,
            anchor=corpus.anchor,
            policy=corpus.policy,
            reader_lane=case.reader_lane,
            reader_scope=case.reader_scope,
            query=case.query,
            reference_time_utc=corpus.reference_time_utc,
            min_eligible_age_seconds=direct.MIN_ELIGIBLE_AGE_SECONDS,
            max_results=max_results,
            synthetic_only=True,
        ),
        iterations,
    )
    fts_res, fts_err, fts_ms = _run_timed(
        lambda: fts.query_fresh_verified(
            corpus.index_dir,
            case.query,
            source_path=corpus.source_path,
            anchor=corpus.anchor,
            policy=corpus.policy,
            reader_lane=case.reader_lane,
            reader_scope=case.reader_scope,
            reference_time_utc=corpus.reference_time_utc,
            min_eligible_age_seconds=direct.MIN_ELIGIBLE_AGE_SECONDS,
            max_results=max_results,
        ),
        iterations,
    )

    direct_status = "REFUSED" if direct_err is not None else str(direct_res["status"])
    fts_status = "REFUSED" if fts_err is not None else str(fts_res["status"])
    direct_hits = [] if direct_res is None else _hit_identities(direct_res)
    fts_hits = [] if fts_res is None else _hit_identities(fts_res)

    expected_offsets = {corpus.tag_to_offset[t] for t in case.expected_tags}
    forbidden_offsets = {corpus.tag_to_offset[t] for t in case.forbid_tags}
    direct_offsets = {h[0] for h in direct_hits}
    fts_offsets = {h[0] for h in fts_hits}

    authority_ok = (
        (direct_res is None or direct_res.get("authority") == AUTHORITY)
        and (fts_res is None or fts_res.get("authority") == AUTHORITY)
        and (direct_res is None or direct_res.get("raw_fallback_used") is False)
        and (fts_res is None or fts_res.get("raw_fallback_used") is False)
        and (direct_res is None or direct_res.get("rco_events_excluded_by_policy") is True)
        and (fts_res is None or fts_res.get("rco_events_excluded_by_policy") is True)
    )

    parity_ok = (
        direct_status == fts_status
        and direct_err == fts_err
        and direct_hits == fts_hits
        and authority_ok
    )

    false_positives = len((direct_offsets | fts_offsets) - expected_offsets)
    false_negatives = len(expected_offsets - (direct_offsets & fts_offsets))
    forbidden_hit_count = len((direct_offsets | fts_offsets) & forbidden_offsets)

    status_ok = (
        direct_status == case.expected_status
        and fts_status == case.expected_status
        and (case.expected_refusal_reason is None or direct_err == case.expected_refusal_reason)
    )
    accuracy_ok = (
        status_ok
        and false_positives == 0
        and false_negatives == 0
        and forbidden_hit_count == 0
    )

    direct_med = statistics.median(direct_ms)
    fts_med = statistics.median(fts_ms)
    speedup = round(direct_med / fts_med, 2) if fts_med > 0 else 0.0

    return {
        "case_id": case.case_id,
        "category": case.category,
        "reader_lane": case.reader_lane,
        "reader_scope": case.reader_scope,
        "expected_status": case.expected_status,
        "direct_status": direct_status,
        "fts_status": fts_status,
        "direct_error": direct_err,
        "fts_error": fts_err,
        "expected_hit_count": len(expected_offsets),
        "direct_hit_count": len(direct_hits),
        "fts_hit_count": len(fts_hits),
        "parity_ok": parity_ok,
        "accuracy_ok": accuracy_ok,
        "false_positives": false_positives,
        "false_negatives": false_negatives,
        "forbidden_hit_count": forbidden_hit_count,
        "direct_median_ms": round(direct_med, 3),
        "direct_min_ms": round(min(direct_ms), 3),
        "fts_median_ms": round(fts_med, 3),
        "fts_min_ms": round(min(fts_ms), 3),
        "speedup_ratio": speedup,
    }


def run_offline_benchmark(
    *,
    work_dir: Path | None = None,
    filler_rows: int = DEFAULT_FILLER_ROWS,
    iterations: int = DEFAULT_ITERATIONS,
    seed: int = DEFAULT_SEED,
    max_results: int = direct.MAX_SELECTED_ROWS,
    cases: Sequence[BenchCase] | None = None,
) -> dict[str, Any]:
    """Run the complete synthetic FTS5 vs. filtered direct comparison and return a JSON report."""
    if type(filler_rows) is not int or not (0 <= filler_rows <= MAX_FILLER_ROWS):
        raise ValueError(f"filler_rows must be an int in 0..{MAX_FILLER_ROWS}")
    if type(iterations) is not int or not (1 <= iterations <= MAX_ITERATIONS):
        raise ValueError(f"iterations must be an int in 1..{MAX_ITERATIONS}")
    if type(max_results) is not int or not (1 <= max_results <= direct.MAX_SELECTED_ROWS):
        raise ValueError(f"max_results must be an int in 1..{direct.MAX_SELECTED_ROWS}")

    selected_cases = tuple(default_bench_cases() if cases is None else cases)
    if not selected_cases:
        raise ValueError("at least one benchmark case is required")

    def _execute(root: Path) -> dict[str, Any]:
        corpus = build_synthetic_corpus(root, filler_rows=filler_rows, seed=seed)
        case_reports = [
            evaluate_bench_case(corpus, c, iterations=iterations, max_results=max_results)
            for c in selected_cases
        ]

        parity_mismatches = sum(1 for r in case_reports if not r["parity_ok"])
        accuracy_mismatches = sum(1 for r in case_reports if not r["accuracy_ok"])
        false_positives_total = sum(r["false_positives"] for r in case_reports)
        false_negatives_total = sum(r["false_negatives"] for r in case_reports)
        forbidden_hits_total = sum(r["forbidden_hit_count"] for r in case_reports)
        direct_total_med = sum(r["direct_median_ms"] for r in case_reports)
        fts_total_med = sum(r["fts_median_ms"] for r in case_reports)
        aggregate_speedup = (
            round(direct_total_med / fts_total_med, 2) if fts_total_med > 0 else 0.0
        )

        categories: dict[str, dict[str, Any]] = {}
        for r in case_reports:
            cat = categories.setdefault(
                r["category"],
                {
                    "cases": 0,
                    "passed": 0,
                    "parity_mismatches": 0,
                    "accuracy_mismatches": 0,
                    "direct_median_ms_sum": 0.0,
                    "fts_median_ms_sum": 0.0,
                },
            )
            cat["cases"] += 1
            if r["parity_ok"] and r["accuracy_ok"]:
                cat["passed"] += 1
            if not r["parity_ok"]:
                cat["parity_mismatches"] += 1
            if not r["accuracy_ok"]:
                cat["accuracy_mismatches"] += 1
            cat["direct_median_ms_sum"] = round(
                cat["direct_median_ms_sum"] + r["direct_median_ms"], 3
            )
            cat["fts_median_ms_sum"] = round(
                cat["fts_median_ms_sum"] + r["fts_median_ms"], 3
            )

        for cat in categories.values():
            f_sum = cat["fts_median_ms_sum"]
            cat["speedup_ratio"] = round(cat["direct_median_ms_sum"] / f_sum, 2) if f_sum > 0 else 0.0

        overall_ok = (
            parity_mismatches == 0
            and accuracy_mismatches == 0
            and false_positives_total == 0
            and false_negatives_total == 0
            and forbidden_hits_total == 0
            and len(corpus.forbidden_needles_found) == 0
        )

        return {
            "schema": SCHEMA,
            "authority": AUTHORITY,
            "synthetic_only": True,
            "live_data_read": False,
            "no_raw_fallback": True,
            "overall_ok": overall_ok,
            "config": {
                "filler_rows": filler_rows,
                "iterations": iterations,
                "seed": seed,
                "max_results": max_results,
                "reference_time_utc": corpus.reference_time_utc,
            },
            "corpus": {
                "total_rows": corpus.total_rows,
                "filler_rows": corpus.filler_rows,
                "targeted_rows": corpus.total_rows - corpus.filler_rows,
                "source_bytes": corpus.source_bytes,
                "index_bytes": corpus.index_bytes,
                "index_build_ms": corpus.index_build_ms,
                "policy_sha256": corpus.policy.policy_sha256(),
                "boundary_sha256": corpus.anchor.boundary_sha256,
                "forbidden_needles_in_index": list(corpus.forbidden_needles_found),
            },
            "summary": {
                "total_cases": len(case_reports),
                "passed_cases": sum(
                    1 for r in case_reports if r["parity_ok"] and r["accuracy_ok"]
                ),
                "parity_mismatches": parity_mismatches,
                "accuracy_mismatches": accuracy_mismatches,
                "false_positives_total": false_positives_total,
                "false_negatives_total": false_negatives_total,
                "forbidden_hits_total": forbidden_hits_total,
                "direct_total_median_ms": round(direct_total_med, 3),
                "fts_total_median_ms": round(fts_total_med, 3),
                "aggregate_speedup_ratio": aggregate_speedup,
                "by_category": categories,
            },
            "cases": case_reports,
        }

    if work_dir is not None:
        return _execute(work_dir)
    with tempfile.TemporaryDirectory(prefix="wd-mind-fts-bench-") as tmp:
        return _execute(Path(tmp))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline synthetic FTS5 vs. filtered direct log-scan comparison "
            "(latency, accuracy, Finnish compounds, filenames, microseconds, RCO filtering)."
        )
    )
    parser.add_argument(
        "--filler-rows",
        type=int,
        default=DEFAULT_FILLER_ROWS,
        help=f"Synthetic filler rows (0..{MAX_FILLER_ROWS}, default {DEFAULT_FILLER_ROWS}).",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=DEFAULT_ITERATIONS,
        help=f"Timed iterations per query (1..{MAX_ITERATIONS}, default {DEFAULT_ITERATIONS}).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"Deterministic RNG seed (default {DEFAULT_SEED}).",
    )
    parser.add_argument(
        "--max-results",
        type=int,
        default=direct.MAX_SELECTED_ROWS,
        help=f"Selected rows per query (1..{direct.MAX_SELECTED_ROWS}, default {direct.MAX_SELECTED_ROWS}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit compact canonical JSON report (default also emits JSON).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_offline_benchmark(
            filler_rows=args.filler_rows,
            iterations=args.iterations,
            seed=args.seed,
            max_results=args.max_results,
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["overall_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
