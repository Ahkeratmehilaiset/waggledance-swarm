# SPDX-License-Identifier: BUSL-1.1
"""Synthetic checks for filtered-direct identifier comparison.

Runtime drops a row when the identifier remains after format characters are
removed and whitespace is collapsed. These cases use invented tokens only.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import wd_mind_content_query_readonly as reader
from tools import wd_mind_filtered_direct as direct


_RECALL = (
    "token on validi",
    "mittaus kesti 12 µs ja valmistui",
    "tiedosto wd_mind_filtered_direct.py pysyi",
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "emoji ok \U0001f41d",
)


def _runtime_hit(term: str, row: str) -> bool:
    policy = reader.IdentifierPolicy((reader._normalize_identifier(term),))
    return policy.contains(reader._normalize(row, 10000))


def test_obscured_identifier_in_row_text_matches_runtime_and_is_refused():
    cases = (
        ("acct-7741", "prefix acct-\u200b7741 suffix"),
        ("acct7741", "prefix acct\u00ad7741 suffix"),
        ("acct 7741", "prefix acct\t7741 suffix"),
        ("acct 7741", "prefix acct  7741 suffix"),
        ("acct-\u200b7741", "prefix acct-7741 suffix"),
    )
    for term, row in cases:
        assert _runtime_hit(term, row) is True
        assert direct.screen_text(row, identifier_terms=frozenset({term})) == (
            False,
            "pii_identifier",
        )


def test_identifier_fold_does_not_join_distinct_tokens_or_drop_technical_text():
    assert direct.screen_text(
        "prefix acct 7741 suffix",
        identifier_terms=frozenset({"acct7741", "acct-7741"}),
    ) == (True, "ok")
    assert direct.screen_text(
        "prefix ACCT-7741 suffix",
        identifier_terms=frozenset({"acct-7741"}),
    ) == (False, "pii_identifier")
    assert direct.screen_text(
        "prefix \uFB01le-id suffix",
        identifier_terms=frozenset({"file-id"}),
    ) == (False, "pii_identifier")
    for row in _RECALL:
        assert _runtime_hit("acct-7741", row) is False
        assert direct.screen_text(row, identifier_terms=frozenset({"acct-7741"})) == (
            True,
            "ok",
        )


def test_marker_fold_matches_runtime_and_keeps_existing_exclusions():
    assert reader._normalize("keep  me", 10000) == "keep me"
    assert direct.screen_text(
        "keep me",
        extra_blocked_markers=frozenset({"keep  me"}),
    ) == (False, "blocked_marker")
    assert direct.screen_text(
        "keep\tme",
        extra_blocked_markers=frozenset({"keep me"}),
    ) == (False, "blocked_marker")
    assert direct.screen_text(
        "keepme",
        extra_blocked_markers=frozenset({"keep\u200bme"}),
    ) == (False, "blocked_marker")
    assert direct.screen_text(
        "prefix keep me suffix",
        extra_blocked_markers=frozenset({"keep me"}),
    ) == (False, "blocked_marker")
    assert direct.screen_text("see hel\u200bdout now") == (False, "sealed_marker")
    assert direct.screen_text("see held out now") == (True, "ok")
    assert reader._normalize("see held out now", 10000).lower().find("heldout") < 0
    assert direct.screen_text("salasana: keksitty")[0] is False
    assert direct.screen_text("the heldout note stays out") == (False, "sealed_marker")
    assert direct.screen_text("write me at person@example.com") == (False, "pii_email")

    obscured = "acct-\u200b7741"
    plain = "acct-7741"
    obscured_hash = direct.build_default_five_builder_policy(
        identifier_terms=(obscured,)
    ).policy_sha256()
    plain_hash = direct.build_default_five_builder_policy(
        identifier_terms=(plain,)
    ).policy_sha256()
    assert obscured_hash != plain_hash
    stored = hashlib.sha256(
        json.dumps([obscured.casefold()], ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    assert obscured.casefold() != plain.casefold()
    assert stored != hashlib.sha256(
        json.dumps([plain.casefold()], ensure_ascii=False).encode("utf-8")
    ).hexdigest()


_BENIGN_FINNISH_TECHNICAL_CASES = (
    ("jatkuvuustarkistin", "Ajetaan jatkuvuustarkistin ilman virheitä testissä."),
    ("tarkistussummavirhe", "Korjattiin tarkistussummavirhe lokilukijan alkupäässä."),
    ("palautusmekanismi", "Uusi palautusmekanismi toimii paikallisesti."),
    ("seulontapolitiikka", "Päivitetty seulontapolitiikka säilyttää suomen sanat."),
    ("wd_bridge_mind_session.py", "Muokattiin tiedostoa wd_bridge_mind_session.py puhtaasti."),
    ("create_selected_row_resolver", "Kutsuttiin funktiota create_selected_row_resolver testissä."),
    ("prepare_screened_index_rows", "Ajettiin prepare_screened_index_rows synteettisellä lokilla."),
    ("tarkiste_alpha", "Laskettu token on validi ja tarkiste_alpha ok."),
    ("tarkiste_beta", "Vanha token on kuitattu ja tarkiste_beta valmis."),
    ("tarkiste_gamma", "Kirjattu token is active for tarkiste_gamma check."),
    ("latenssi_a", "Mitattu latenssi_a oli 420 \u00b5s paikallisesti."),
    ("latenssi_b", "Keskiarvo latenssi_b pysyi alle 15 \u00b5s rajan."),
    ("latenssi_c", "Suora latenssi_c tulos oli 85 \u03bcs ajossa."),
    ("muisti_a", "Varaus muisti_a on 16 MiB ja kesto 250 ms."),
    ("nopeus_b", "Nopeus nopeus_b on 12.5 MB/s ja 99.5% vihreä."),
    ("ajo_vihrea", "Testi ajo_vihrea meni läpi \u2705 kokonaan."),
    ("haku_nopea", "Indeksoitu haku_nopea vastasi \U0001f680 nopeasti."),
    (
        "37540033025f3b19dd513212f43adc8ad1d9a4e4",
        "Commit 37540033025f3b19dd513212f43adc8ad1d9a4e4 varmennettu.",
    ),
    ("a" * 64, "Tiiviste " + ("a" * 64) + " täsmää manifestiin."),
    ("tools/wd_mind_filtered_direct.py", "Tiedosto tools/wd_mind_filtered_direct.py läpäisi testit."),
    ("build-fix-20261214", "Tehtävä build-fix-20261214 on valmis."),
)

_SENSITIVE_EXCLUDED_CASES = (
    ("probe_hetu_1", "probe_hetu_1 010190-123A synteettinen", "pii_hetu"),
    ("probe_hetu_2", "probe_hetu_2 150605A456B synteettinen", "pii_hetu"),
    ("probe_ytunnus", "probe_ytunnus 1234567-8 synteettinen", "pii_ytunnus"),
    ("probe_cc", "probe_cc 4111111111111111 synteettinen", "pii_credit_card"),
    ("probe_ph_intl", "probe_ph_intl +358 40 123 4567 synteettinen", "pii_phone"),
    ("probe_ph_local", "probe_ph_local 040 123 4567 synteettinen", "pii_phone"),
    ("probe_ph_label", "probe_ph_label puhelin: 0401234567 synteettinen", "pii_phone"),
    ("probe_tok_kv", "probe_tok_kv token=SyntheticSecretValue99", "secret"),
    ("probe_pw_is", "probe_pw_is password is SyntheticPassword99", "secret"),
    ("probe_sal_on", "probe_sal_on salasana on SynteettinenSalasana99", "secret"),
    ("probe_sec_on", "probe_sec_on secret on SynteettinenAvain99", "secret"),
    ("probe_key_5x5", "probe_key_5x5 ABCDE-12345-FGHIJ-67890-KLMNO", "secret"),
    ("probe_key_nd", "probe_key_nd 12-abcd1-efgh2-ijkl3-mnop4-qrst5", "secret"),
    ("probe_owner_hex", "probe_owner_hex owner=" + ("0123456789abcdef" * 2), "secret"),
    ("probe_b64", "probe_b64 Q2FuYXJ5U2VjcmV0QmFzZTY0VmFsdWUxMjM0NTY3OA==", "secret"),
    ("probe_mix_cyr", "probe_mix_cyr Latin and \u043f\u0440\u0438\u0432\u0435\u0442 text", "mixed_script"),
    ("probe_ctrl_esc", "probe_ctrl_esc contains \x1b[31m escape", "text_bounds"),
)


def test_defensive_screening_blocks_17_sensitive_divergences_and_preserves_21_benign_cases():
    assert len(_BENIGN_FINNISH_TECHNICAL_CASES) == 21
    assert len(_SENSITIVE_EXCLUDED_CASES) == 17

    for probe, text in _BENIGN_FINNISH_TECHNICAL_CASES:
        assert direct.screen_text(text) == (True, "ok"), probe

    for probe, text, expected_reason in _SENSITIVE_EXCLUDED_CASES:
        ok, reason = direct.screen_text(text)
        assert ok is False, probe
        assert reason == expected_reason, (probe, reason)

    # Benign technical numeric shapes and Finnish prose do not false-trigger checks.
    for benign_numeric in (
        "version v1.2.304 built at 2026-12-30T12:00:00Z",
        "ci run 1234567890 passed on branch_name: feat/mind-20261230",
        "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "ops/windows/reboot/Deploy-WdReboot2Bundle.ps1 checked",
        "käsittelyaika 17 \u03bcs, secret on selvä, vertailu 125\u03bcs",
    ):
        assert direct.screen_text(benign_numeric) == (True, "ok"), benign_numeric


def test_preindex_builder_and_read_time_query_parity_on_defensive_screening(tmp_path: Path):
    from tools import wd_mind_fts_candidates as fts

    ref_time = "2026-12-30T12:10:00Z"
    events = []
    for idx, (_, text) in enumerate(_BENIGN_FINNISH_TECHNICAL_CASES):
        events.append(
            {
                "ts_utc": "2026-12-30T12:00:00Z",
                "agent": "codex-lead-1",
                "type": "message",
                "task_id": f"syn-benign-{idx}",
                "status": "info",
                "to": "codex-tools-1",
                "role": "builder",
                "message": text,
                "payload": {},
            }
        )
    for idx, (_, text, _) in enumerate(_SENSITIVE_EXCLUDED_CASES):
        events.append(
            {
                "ts_utc": "2026-12-30T12:00:00Z",
                "agent": "gemini-build-1",
                "type": "message",
                "task_id": f"syn-excl-{idx}",
                "status": "info",
                "to": "codex-tools-1",
                "role": "builder",
                "message": text,
                "payload": {},
            }
        )

    log_path = tmp_path / "synthetic-screen.jsonl"
    raw = b"".join(
        (json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        for ev in events
    )
    log_path.write_bytes(raw)

    anchor = direct.compute_source_anchor(
        log_path, source_identity="syn-screen-id", generation="syn-screen-gen"
    )
    policy = direct.build_default_five_builder_policy()

    prepared = direct.prepare_screened_index_rows(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=ref_time,
    )
    assert len(prepared) == len(_BENIGN_FINNISH_TECHNICAL_CASES)

    index_dir = tmp_path / "index"
    index_dir.mkdir()
    fts.build_fresh_screened(
        index_dir,
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=ref_time,
    )

    for probe, _ in _BENIGN_FINNISH_TECHNICAL_CASES:
        d_res = direct.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            query=probe,
            reference_time_utc=ref_time,
        )
        f_res = fts.query_fresh_verified(
            index_dir,
            probe,
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            reference_time_utc=ref_time,
        )
        assert d_res["status"] == "FOUND", probe
        assert f_res["status"] == "FOUND", probe
        assert d_res["results"] == f_res["results"], probe

    for probe, _, _ in _SENSITIVE_EXCLUDED_CASES:
        d_res = direct.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            query=probe,
            reference_time_utc=ref_time,
        )
        f_res = fts.query_fresh_verified(
            index_dir,
            probe,
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            reference_time_utc=ref_time,
        )
        assert d_res["status"] == "NOT_FOUND", probe
        assert f_res["status"] == "NOT_FOUND", probe
        assert d_res["results"] == [] and f_res["results"] == [], probe


# --------------------------------------------------------------------------- shared sealed minimum

# One row per runtime sealed marker. Each carries the marker only inside a longer
# word or in another case, so none of the word-bounded sealed patterns sees it.
_FLOOR_ROWS = (
    ("sealed", "canary_floor_a", "floor row canary_floor_a kept in an unsealed envelope"),
    ("gold", "canary_floor_b", "floor row canary_floor_b about the GOLDEN sample"),
    ("heldout", "canary_floor_c", "floor row canary_floor_c in the withheldout batch"),
    ("judge", "canary_floor_d", "floor row canary_floor_d was prejudged early"),
)
_FLOOR_VISIBLE = ("canary_floor_visible", "floor row canary_floor_visible is an ordinary builder notice")
_FLOOR_REF = "2026-12-30T12:10:00Z"


def _floor_event(agent: str, message: str, index: int) -> dict:
    return {
        "ts_utc": "2026-12-30T12:00:00Z",
        "agent": agent,
        "type": "message",
        "task_id": f"syn-floor-{index}",
        "status": "info",
        "to": "codex-tools-1",
        "role": "builder",
        "message": message,
        "payload": {},
    }


def _both_default_policies() -> dict:
    """The two policy constructors, each called without any optional marker extras."""
    five = direct.build_default_five_builder_policy()
    document = {
        "schema": direct.SCHEMA_CONTENT_POLICY_V3,
        "lanes": sorted(direct.BUILDER_SOURCE_ALLOWLIST),
        "types": sorted(direct.ALLOWED_EVENT_TYPES),
        "task_scope": direct.CONTENT_POLICY_V3_TASK_SCOPE,
        "removed_source_refs": [direct.canonical_event_sha256(_floor_event("fable-5", "never written", 99))],
        "max_message_chars": direct.MAX_MESSAGE_CHARS,
        "max_chunk_chars": direct.CONTENT_POLICY_V3_MAX_CHUNK_CHARS,
    }
    content = direct.filtered_direct_policy_from_content_v3(
        json.dumps(document, separators=(",", ":")).encode("utf-8"),
        reader_permissions=dict(five.reader_permissions),
    )
    return {"five_builder_default": five, "content_v3_default": content}


def test_the_shared_minimum_is_exactly_the_runtime_sealed_marker_list():
    assert direct.RUNTIME_SEALED_MARKERS == reader.SEALED_MARKERS
    assert direct.RUNTIME_SEALED_MARKERS == ("sealed", "gold", "heldout", "judge")
    assert [marker for marker, _, _ in _FLOOR_ROWS] == list(direct.RUNTIME_SEALED_MARKERS)
    for marker, _, text in _FLOOR_ROWS:
        assert marker in text.casefold()
        # The gap this closes: no word-bounded sealed pattern matches these rows.
        assert not any(pattern.search(text) for pattern in direct._SEALED_STUDY_PATTERNS), marker


def test_text_screen_applies_the_minimum_without_any_marker_argument():
    for marker, _, text in _FLOOR_ROWS:
        assert direct.screen_text(text) == (False, "sealed_marker"), marker
        # Neither marker argument can switch it off.
        assert direct.screen_text(text, block_sealed_markers=False) == (False, "sealed_marker"), marker
        assert direct.screen_text(text, extra_blocked_markers=frozenset()) == (False, "sealed_marker"), marker
        # A policy that lists the marker itself keeps its own reason.
        assert direct.screen_text(text, extra_blocked_markers=frozenset({marker})) == (False, "blocked_marker"), marker
    # Obscured forms fold to the same marker.
    assert direct.screen_text("floor row kept in a ju\u200bdge note") == (False, "sealed_marker")
    assert direct.screen_text("floor row about the \uff27\uff2f\uff2c\uff24 sample") == (False, "sealed_marker")
    assert direct.screen_text(_FLOOR_VISIBLE[1]) == (True, "ok")
    assert direct.screen_text("see held out now") == (True, "ok")


def test_minimum_keeps_stricter_custom_exclusions_and_the_identifier_contract():
    # Custom markers still exclude, with their own reason, rows the minimum would keep.
    assert direct.screen_text(_FLOOR_VISIBLE[1], extra_blocked_markers=frozenset({"ordinary builder"})) == (
        False,
        "blocked_marker",
    )
    # A private identifier is reported as such, before any marker reason.
    assert direct.screen_text(
        "floor row acct-7741 was prejudged early", identifier_terms=frozenset({"acct-7741"})
    ) == (False, "pii_identifier")
    assert direct.screen_text(_FLOOR_VISIBLE[1], identifier_terms=frozenset({"acct-7741"})) == (True, "ok")
    # Secrets and personal data keep their earlier, more specific reasons.
    assert direct.screen_text("write me at person@example.com about the gold sample") == (False, "pii_email")
    # Every benign technical row of this file is still kept.
    for probe, text in _BENIGN_FINNISH_TECHNICAL_CASES:
        assert direct.screen_text(text) == (True, "ok"), probe


def test_both_default_policies_exclude_the_four_rows_at_build_and_at_read(tmp_path: Path):
    events = [_floor_event("codex-lead-1", _FLOOR_VISIBLE[1], 0)]
    for index, (_, _, text) in enumerate(_FLOOR_ROWS, start=1):
        events.append(_floor_event("gemini-build-1", text, index))
    log_path = tmp_path / "synthetic-floor.jsonl"
    log_path.write_bytes(
        b"".join(
            (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            for event in events
        )
    )
    anchor = direct.compute_source_anchor(log_path, source_identity="syn-floor-id", generation="syn-floor-gen")
    policies = _both_default_policies()
    assert sorted(policies) == ["content_v3_default", "five_builder_default"]
    for name, policy in policies.items():
        # Both are built without optional extras: the minimum does not come from the policy.
        assert policy.extra_blocked_markers == frozenset(), name
        prepared = direct.prepare_screened_index_rows(
            source_path=log_path, anchor=anchor, policy=policy, reference_time_utc=_FLOOR_REF
        )
        assert [row["source_offset"] for row in prepared] == [0], name
        for marker, token, _ in _FLOOR_ROWS:
            found = direct.search_filtered_direct(
                source_path=log_path,
                anchor=anchor,
                policy=policy,
                reader_lane="codex-lead-1",
                reader_scope="builders_shared",
                query=token,
                reference_time_utc=_FLOOR_REF,
            )
            assert found["status"] == "NOT_FOUND" and found["results"] == [], (name, marker)
        visible = direct.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="codex-lead-1",
            reader_scope="builders_shared",
            query=_FLOOR_VISIBLE[0],
            reference_time_utc=_FLOOR_REF,
        )
        assert [hit["source_offset"] for hit in visible["results"]] == [0], name


# --------------------------------------------------------------------------- structural privacy (screening_v7)

_STRUCTURAL_CORE_FIVE = (
    ("struct_uuid", "probe_uuid_1", "probe_uuid_1 12345678-1234-4123-8123-123456789abc", "pii_uuid", "12345678-1234"),
    ("struct_win_path", "probe_win_1", r"probe_win_1 D:\Private\My Folder\report.txt", "pii_path", "Private"),
    ("struct_unc_path", "probe_unc_1", r"probe_unc_1 \\fileserver\private\report.txt", "pii_path", "fileserver"),
    ("struct_posix_etc", "probe_etc_1", "probe_etc_1 /etc/shadow/sample", "pii_path", "shadow"),
    ("struct_url_plain", "probe_url_1", "probe_url_1 https://internal.example.invalid/path?k=v", "pii_url", "internal.example"),
)

_SCREENING_V5_CASES = (
    ("dot", "user@example.invalid.", "pii_email"),
    ("dash", "user@example.invalid-", "pii_email"),
    ("local", "k\u00e4ytt\u00e4j\u00e4@example.invalid", "pii_email"),
    ("domain", "user@esimerkki\u00e4.fi", "pii_email"),
    ("at", "user\u200b@example.invalid", "pii_email"),
    ("key", "_password=value", "secret"),
    ("smtp", "Smtp__Password=value", "secret"),
    ("attr", "self._token = value", "secret"),
    ("split", "pass\u200bword=value", "secret"),
    ("short", "password=abc", "secret"),
    ("blob", "blob=AbCdEfGhIjKlMnOpQrStUvWxYz1234AbCd", "secret"),
    ("id", "0101\u200b90-123A", "pii_hetu"),
    ("company", "1234\u200b567-8", "pii_ytunnus"),
    ("card", "4111\u200b1111\u200b1111\u200b1111", "pii_credit_card"),
    ("phone", "04012\u200b34567", "pii_phone"),
    ("intl", "+35840\u200b123\u200b4567", "pii_phone"),
    ("bearer", "Bearer abcdefgh\u200bijklmnop", "secret"),
    ("cloud", "AKIAABCD\u200bEFGHIJKLMNOP", "secret"),
    ("iban_space", "FI21 1234 5600 0007 85", "pii_iban"),
    ("iban_tab", "FI21\t1234\t5600\t0007\t85", "pii_iban"),
    ("iban_dot", "FI21.1234.5600.0007.85", "pii_iban"),
    ("iban_slash", "FI21/1234/5600/0007/85", "pii_iban"),
    ("iban_hyphen", "FI21-1234-5600-0007-85", "pii_iban"),
)

# A value that follows is/on directly, with or without a colon or equals sign.
# The live reader drops each of these as a credential.
_SCREENING_V5_IS_ON_CASES = (
    ("isc", "password is: hunter2", "secret"),
    ("onc", "salasana on: hunter2", "secret"),
    ("ise", "password is=hunter2", "secret"),
    ("isp", "passwd is,hunter2", "secret"),
    ("ond", "tunnussana on-hunter2", "secret"),
    ("tkc", "token is: abcd1234", "secret"),
    ("tke", "my_token on= abcd1234", "secret"),
    ("scc", "secret on: hunter", "secret"),
    ("scd", "secret is:Hunter2", "secret"),
    ("pem", "-----BEGIN -----", "secret"),
    ("pmt", "-----BEGIN\tKEY\u00a0-----", "secret"),
    ("pin", "pin\u00a0\u00a0koodi: 1234", "secret"),
)
_SCREENING_V5_CASES = _SCREENING_V5_CASES + _SCREENING_V5_IS_ON_CASES

# The two written exceptions to the live reader's credential rule stay eligible.
_SCREENING_V5_KEPT_PROSE = (
    "Laskettu token on validi ja valmis.",
    "my_token on kuitattu eilen.",
    "token is active for the check.",
    "secret on selv\u00e4, jatketaan.",
    "secret is known to nobody here.",
)

_STRUCTURAL_EXTRA_CASES = (
    ("struct_uuid_zw", "probe_uuid_zw", "probe_uuid_zw 12345678-1234-\u200b4123-8123-123456789abc", "pii_uuid"),
    ("struct_win_fwd", "probe_win_fwd", "probe_win_fwd D:/Private/report.txt", "pii_path"),
    ("struct_tilde", "probe_tilde_1", "probe_tilde_1 ~/private/notes.txt", "pii_path"),
    ("struct_tilde_user", "probe_tilde_u", "probe_tilde_u ~alice/secrets.txt", "pii_path"),
    ("struct_posix_wrap", "probe_etc_wrap", "probe_etc_wrap (/etc/shadow) and /et\u200bc/passwd", "pii_path"),
    ("struct_url_zw", "probe_url_zw", "probe_url_zw htt\u200bps://internal.example.invalid/path", "pii_url"),
    ("struct_url_num", "probe_url_num", "probe_url_num 123.http://internal.example.invalid/path", "pii_url"),
    ("struct_url_cred", "probe_url_cred", "probe_url_cred https://user:pass@internal.example.invalid/path", "secret"),
) + tuple(
    (key, f"v5_{key}", f"v5_{key} {sample}", reason)
    for key, sample, reason in _SCREENING_V5_CASES
)

_FIVE_LANE_BENIGN_CASES = (
    ("codex-lead-1", "jatkuvuustarkistin", "Ajetaan jatkuvuustarkistin tiedostolle tools/wd_mind_filtered_direct.py."),
    ("codex-tools-1", "tietokantayhteysvirhe", "Korjattu tietokantayhteysvirhe nopeus 12.5 MB/s ja ~15 ms."),
    ("fable-5", "create_selected_row_resolver", "Kutsuttiin create_selected_row_resolver latenssi 420 \u00b5s ja 85 \u03bcs."),
    ("gemini-build-1", "tarkiste_suomi_ok", "Laskettu tarkiste_suomi_ok token on validi ./ops/windows/reboot/Deploy-WdReboot2Bundle.ps1 \u2705."),
    ("grok-build-1", "build-fix-20261214", "Tehtävä build-fix-20261214 commit 37540033025f3b19dd513212f43adc8ad1d9a4e4 ok."),
)


def test_structural_privacy_enforces_at_least_legacy_protection_and_keeps_benign_text():
    assert direct.SCREENING_FORMAT_VERSION == "screening_v7"
    legacy_policy = reader.IdentifierPolicy(frozenset())

    for cid, _, text, expected_reason, raw_fragment in _STRUCTURAL_CORE_FIVE:
        legacy_action, legacy_value = reader._classify_with_policy(text, 4096, legacy_policy)
        assert legacy_action == "DROP" or raw_fragment not in legacy_value, (cid, legacy_action, legacy_value)
        assert direct.screen_text(text) == (False, expected_reason), cid

    for cid, _, text, expected_reason in _STRUCTURAL_EXTRA_CASES:
        assert direct.screen_text(text) == (False, expected_reason), cid

    for key, sample, _ in _SCREENING_V5_IS_ON_CASES:
        legacy_action, _legacy_value = reader._classify_with_policy(sample, 4096, legacy_policy)
        assert legacy_action == "DROP", key
    for text in _SCREENING_V5_KEPT_PROSE:
        assert direct.screen_text(text) == (True, "ok"), text

    for _, _, text in _FIVE_LANE_BENIGN_CASES:
        assert direct.screen_text(text) == (True, "ok"), text
    for probe, text in _BENIGN_FINNISH_TECHNICAL_CASES:
        assert direct.screen_text(text) == (True, "ok"), probe


def test_structural_privacy_parity_across_filtered_direct_and_fts_five_lanes_no_exposure(tmp_path: Path):
    import sqlite3
    from tools import wd_mind_fts_candidates as fts

    assert direct.BUILDER_SOURCE_ALLOWLIST == frozenset(
        {"codex-lead-1", "codex-tools-1", "fable-5", "gemini-build-1", "grok-build-1"}
    )
    ref_time = "2027-01-01T12:10:00Z"
    events: list[dict] = []
    for idx, (lane, _, text) in enumerate(_FIVE_LANE_BENIGN_CASES):
        events.append(
            {
                "ts_utc": "2027-01-01T12:00:00Z",
                "agent": lane,
                "type": "message",
                "task_id": f"syn-s4-benign-{idx}",
                "status": "info",
                "to": "codex-lead-1",
                "role": "builder",
                "message": text,
                "payload": {},
            }
        )
    all_struct = [(c[0], c[1], c[2]) for c in _STRUCTURAL_CORE_FIVE] + [
        (c[0], c[1], c[2]) for c in _STRUCTURAL_EXTRA_CASES
    ]
    for idx, (_, _, text) in enumerate(all_struct):
        events.append(
            {
                "ts_utc": "2027-01-01T12:00:00Z",
                "agent": "gemini-build-1",
                "type": "message",
                "task_id": f"syn-s4-struct-{idx}",
                "status": "info",
                "to": "fable-5",
                "role": "builder",
                "message": text,
                "payload": {},
            }
        )
    # RCO-authored and RCO-addressed rows remain excluded alongside structural rows.
    events.append(
        {
            "ts_utc": "2027-01-01T12:00:00Z",
            "agent": "claude-rco-1",
            "type": "message",
            "task_id": "syn-s4-rco-author",
            "status": "info",
            "to": "codex-lead-1",
            "role": "rco",
            "message": "rco_author_probe_secret_free_text",
            "payload": {},
        }
    )
    events.append(
        {
            "ts_utc": "2027-01-01T12:00:00Z",
            "agent": "codex-lead-1",
            "type": "message",
            "task_id": "syn-s4-rco-route",
            "status": "info",
            "to": "claude-rco-2",
            "role": "builder",
            "message": "rco_route_probe_secret_free_text",
            "payload": {},
        }
    )

    log_path = tmp_path / "syn_structural.jsonl"
    log_path.write_bytes(
        b"".join(
            (json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            for ev in events
        )
    )
    anchor = direct.compute_source_anchor(
        log_path, source_identity="syn-s4-id", generation="syn-s4-gen"
    )
    policy = direct.build_default_five_builder_policy()

    prepared = direct.prepare_screened_index_rows(
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=ref_time,
    )
    assert len(prepared) == len(_FIVE_LANE_BENIGN_CASES)

    idx_dir = tmp_path / "idx_s4"
    idx_dir.mkdir()
    db_path = fts.build_fresh_screened(
        idx_dir,
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=ref_time,
    )

    for lane, probe, _ in _FIVE_LANE_BENIGN_CASES:
        d_res = direct.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            query=probe,
            reference_time_utc=ref_time,
        )
        f_res = fts.query_fresh_verified(
            idx_dir,
            probe,
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            reference_time_utc=ref_time,
        )
        assert d_res["status"] == "FOUND", (lane, probe)
        assert f_res["status"] == "FOUND", (lane, probe)
        assert d_res["results"] == f_res["results"], (lane, probe)
        assert d_res["authority"] == "none" and f_res["authority"] == "none"

    excluded_queries = [probe for _, probe, _ in all_struct] + [
        "12345678-1234-4123-8123-123456789abc",
        "fileserver",
        "shadow",
        "internal.example.invalid",
        "rco_author_probe_secret_free_text",
        "rco_route_probe_secret_free_text",
    ]
    for query in excluded_queries:
        d_res = direct.search_filtered_direct(
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            query=query,
            reference_time_utc=ref_time,
        )
        f_res = fts.query_fresh_verified(
            idx_dir,
            query,
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            reference_time_utc=ref_time,
        )
        assert d_res["status"] == "NOT_FOUND" and d_res["results"] == [], query
        assert f_res["status"] == "NOT_FOUND" and f_res["results"] == [], query
        serialized = json.dumps({"d": d_res, "f": f_res}, ensure_ascii=False).casefold()
        for forbidden in ("12345678", "fileserver", "shadow", "internal.example", "rco_author_probe", "rco_route_probe"):
            assert forbidden not in serialized, (query, forbidden)

    # Confirm neither the SQLite file bytes nor exact_token holds any excluded structural or RCO token.
    raw_db_text = db_path.read_bytes().decode("latin-1").casefold()
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0) as conn:
        exact_blob = " ".join(row[0] for row in conn.execute("SELECT token FROM exact_token").fetchall()).casefold()
    for forbidden in (
        "12345678",
        "probe_uuid_1",
        "probe_win_1",
        "fileserver",
        "shadow",
        "internal.example",
        "rco_author_probe",
        "rco_route_probe",
    ):
        assert forbidden not in raw_db_text, forbidden
        assert forbidden not in exact_blob, forbidden


def test_screening_v7_invalidates_older_screening_formats_and_rebuilds_cleanly(tmp_path: Path):
    import sqlite3
    import pytest
    from tools import wd_mind_fts_candidates as fts

    assert direct.SCREENING_FORMAT_VERSION == "screening_v7"
    assert fts.screening_policy_version() == "screening_v7"
    assert fts.stored_format_marker() == "exact_tier_v5:screening_v7"

    ref_time = "2027-01-01T12:10:00Z"
    events = [
        {
            "ts_utc": "2027-01-01T12:00:00Z",
            "agent": "codex-lead-1",
            "type": "message",
            "task_id": "syn-v4-benign",
            "status": "info",
            "to": "fable-5",
            "role": "builder",
            "message": "jatkuvuustarkistin token on validi 420 \u00b5s tools/wd_mind_filtered_direct.py",
            "payload": {},
        },
        {
            "ts_utc": "2027-01-01T12:00:00Z",
            "agent": "gemini-build-1",
            "type": "message",
            "task_id": "syn-v4-url",
            "status": "info",
            "to": "fable-5",
            "role": "builder",
            "message": "excluded_v4_url https://internal.example.invalid/path?k=v",
            "payload": {},
        },
        {
            "ts_utc": "2027-01-01T12:00:00Z",
            "agent": "grok-build-1",
            "type": "message",
            "task_id": "syn-v4-uuid",
            "status": "info",
            "to": "fable-5",
            "role": "builder",
            "message": "excluded_v4_uuid 12345678-1234-4123-8123-123456789abc",
            "payload": {},
        },
        {
            "ts_utc": "2027-01-01T12:00:00Z",
            "agent": "gemini-build-1",
            "type": "message",
            "task_id": "syn-v6-iban-dot",
            "status": "info",
            "to": "fable-5",
            "role": "builder",
            "message": "excluded_v6_iban_dot FI21.1234.5600.0007.85",
            "payload": {},
        },
        {
            "ts_utc": "2027-01-01T12:00:00Z",
            "agent": "grok-build-1",
            "type": "message",
            "task_id": "syn-v6-iban-slash",
            "status": "info",
            "to": "fable-5",
            "role": "builder",
            "message": "excluded_v6_iban_slash FI21/1234/5600/0007/85",
            "payload": {},
        },
    ]
    log_path = tmp_path / "syn_v4_invalidation.jsonl"
    records = []
    offset = 0
    chunks = []
    for ev in events:
        raw = (json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        chunks.append(raw)
        records.append(
            {
                "source_offset": offset,
                "source_length": len(raw),
                "text": ev["message"],
                "screened": True,
            }
        )
        offset += len(raw)
    log_path.write_bytes(b"".join(chunks))

    anchor = direct.compute_source_anchor(
        log_path, source_identity="syn-v4-inv-id", generation="syn-v4-inv-gen"
    )
    policy = direct.build_default_five_builder_policy()

    def _expected_name(marker: str) -> str:
        ref_ns, _ = direct._parse_utc_timestamp(ref_time, "reference_time_invalid")
        min_age = direct.MIN_ELIGIBLE_AGE_SECONDS
        binding = {
            "schema": fts.SCHEMA,
            "internal_format_version": marker,
            "source_identity": anchor.source_identity,
            "generation": anchor.generation,
            "boundary_offset": anchor.boundary_offset,
            "boundary_sha256": anchor.boundary_sha256,
            "policy_sha256": policy.policy_sha256(),
            "eligibility_reference_ns": ref_ns,
            "min_eligible_age_seconds": min_age,
            "eligibility_cutoff_ns": ref_ns - (min_age * direct._NS_PER_SECOND),
        }
        encoded = json.dumps(binding, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return "wd-mind-fts-" + hashlib.sha256(encoded).hexdigest()[:32] + ".sqlite3"

    directory = tmp_path / "quiescent_v4"
    directory.mkdir()
    older_markers = (
        "exact_tier_v4",
        "exact_tier_v5:screening_v1",
        "exact_tier_v5:screening_v2",
        "exact_tier_v5:screening_v3",
        "exact_tier_v5:screening_v4",
        "exact_tier_v5:screening_v5",
        "exact_tier_v5:screening_v6",
    )
    old_specs = [(m, directory / _expected_name(m)) for m in older_markers]
    assert len({p for _, p in old_specs}) == len(older_markers)

    old_digests: dict[Path, str] = {}
    for marker, old_path in old_specs:
        fts.build(
            old_path,
            source_identity=anchor.source_identity,
            generation=anchor.generation,
            indexed_end_offset=anchor.boundary_offset,
            policy_sha256=policy.policy_sha256(),
            boundary_sha256=anchor.boundary_sha256,
            rows=records,
        )
        with sqlite3.connect(old_path) as conn:
            conn.execute("UPDATE meta SET internal_format_version = ?", (marker,))
        old_digests[old_path] = hashlib.sha256(old_path.read_bytes()).hexdigest()
        refused = fts.query(
            old_path,
            "jatkuvuustarkistin",
            source_identity=anchor.source_identity,
            generation=anchor.generation,
            policy_sha256=policy.policy_sha256(),
            log_end=anchor.boundary_offset,
            boundary_sha256=anchor.boundary_sha256,
        )
        assert refused["index_state"] == "REBUILD_REQUIRED" and refused["candidates"] == [], marker

    with pytest.raises(direct.FilteredDirectRefused) as pre_err:
        fts.query_fresh_verified(
            directory,
            "jatkuvuustarkistin",
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            reference_time_utc=ref_time,
        )
    assert pre_err.value.code == "index_not_ready_rebuild_required"

    rebuilt = fts.build_fresh_screened(
        directory,
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reference_time_utc=ref_time,
    )
    assert rebuilt.name == _expected_name("exact_tier_v5:screening_v7")
    assert rebuilt not in {p for _, p in old_specs}
    with sqlite3.connect(rebuilt.as_uri() + "?mode=ro", uri=True, timeout=0) as conn:
        assert conn.execute("SELECT internal_format_version FROM meta").fetchone() == (
            "exact_tier_v5:screening_v7",
        )

    for marker, old_path in old_specs:
        assert old_path.is_file(), marker
        assert hashlib.sha256(old_path.read_bytes()).hexdigest() == old_digests[old_path], marker

    found = fts.query_fresh_verified(
        directory,
        "jatkuvuustarkistin",
        source_path=log_path,
        anchor=anchor,
        policy=policy,
        reader_lane="gemini-build-1",
        reader_scope="builders_shared",
        reference_time_utc=ref_time,
    )
    assert found["status"] == "FOUND" and [h["source_offset"] for h in found["results"]] == [0]

    for probe in ("excluded_v4_url", "excluded_v4_uuid", "excluded_v6_iban_dot", "excluded_v6_iban_slash"):
        gone = fts.query_fresh_verified(
            directory,
            probe,
            source_path=log_path,
            anchor=anchor,
            policy=policy,
            reader_lane="gemini-build-1",
            reader_scope="builders_shared",
            reference_time_utc=ref_time,
        )
        assert gone["status"] == "NOT_FOUND" and gone["results"] == [], probe
