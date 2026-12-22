"""Opt-in messages-only source verification and frozen semantic query, read-only.

This module has no CLI, encoder construction, native import, builder, writer or
runtime activation. All inputs are explicit caller bindings. Hashes and HMACs prove
consistency, not operator authority, source authentication, freshness or
same-user ABA resistance. Defaults refuse. No live tuple is provisioned here.

The v2 schemas deliberately admit operator-approved build-lane review
discussion while retaining RCO author/recipient and content exclusions.
Historical v1 projections/decisions are not upgraded. Screening primitives
are extracted from d108d5fc; record/hash/visibility rules derive from 30fc2dbc.
The frozen semantic API uses caller-established providers. Validation uses
synthetic providers; real-provider provenance, native numerical parity,
runtime authority and installed delivery are separate unproven boundaries.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import datetime as dt
import asyncio
import hashlib
import hmac
import importlib
import importlib.util
import json
import os
import re
import threading
import unicodedata
from pathlib import Path
from types import FunctionType, MappingProxyType, ModuleType

_IDLE_CANCEL_READ_BYTES = 1024 * 1024
_IDLE_HISTORY_CANCEL: ContextVar[tuple[int, object] | None] = ContextVar(
    "_wd_mind_idle_history_cancel",
    default=None,
)


def _active_idle_cancel():
    entry = _IDLE_HISTORY_CANCEL.get()
    if entry is None:
        return None
    owner_tid, cancelled = entry
    return cancelled if owner_tid == threading.get_ident() else None


def _check_idle_cancelled():
    """Raise ValueError('owner_stopping') when this thread's idle cancellation signals True."""
    cancelled = _active_idle_cancel()
    if cancelled is None:
        return
    stop_requested = False
    try:
        stop_requested = bool(cancelled())
    except (KeyboardInterrupt, SystemExit, GeneratorExit):
        raise
    except Exception:
        stop_requested = True
    if stop_requested:
        raise ValueError("owner_stopping")


@contextmanager
def _idle_history_cancellation(cancelled):
    """Thread-scoped cooperative cancellation context for background history refreshes."""
    if cancelled is None:
        yield
        return
    if not callable(cancelled):
        raise ValueError("invalid_idle_cancellation")
    parent = _active_idle_cancel()
    if parent is None:
        effective = cancelled
    else:
        def effective():
            return bool(parent()) or bool(cancelled())
    token = _IDLE_HISTORY_CANCEL.set((threading.get_ident(), effective))
    try:
        yield
    finally:
        _IDLE_HISTORY_CANCEL.reset(token)


def _is_active_idle_cancel_error(exc):
    return (
        _active_idle_cancel() is not None
        and type(exc) is ValueError
        and exc.args == ("owner_stopping",)
    )

SEALED_MARKERS = ("sealed", "gold", "heldout", "judge")


def _has_marker(text):
    # Same bounded compatibility/unescape guard as the existing workspace.
    form = text
    for _ in range(4):
        normalized = unicodedata.normalize("NFKC", form).casefold().upper()
        if any(marker in normalized for marker in ("PRIVATE_MARKER", "_DO_NOT_LEAK")):
            return True
        unescaped = re.sub(r"\\u([0-9a-fA-F]{4})", lambda match: chr(int(match[1], 16)), form)
        if unescaped == form:
            return False
        form = unescaped
    return True

MAX_MESSAGE_CHARS = 4096

MAX_CHUNK_CHARS = 300

MIN_CHUNK_CHARS = 16

DROP_TOKENS = frozenset({"credential", "identifier", "personal", "sealed", "mixed_script", "encoding", "empty",
                         "oversize", "unknown"})

_VERBATIM = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.:- ")

_ESCAPE = re.compile(r"_([0-9a-f]{4})")

_OUTPUT = re.compile(r"[A-Za-z0-9._: -]{1,320}\Z")

_CREDENTIAL = (
    re.compile(r"(?i)(?<![a-z0-9])(?:sk-|gh[pousr]_|github_pat_|xox[abposr]-)[a-z0-9_-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{12,}"),
    re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"(?i)\bauthorization\s*[:=]\s*\S{8,}"),
    re.compile(r"(?i)(?<![a-z0-9])(?:[a-z0-9]+_)*(?:password|passwd|pwd|secret|token|api[_-]?key|client[_-]?secret|private[_-]?key"
               r"|access[_-]?key|salasana|tunnussana|pin[-_ ]?koodi)\s*(?:[:=]|\bis\b|\bon\b)\s*\S+"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"),
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]*@"),
    re.compile(r"(?i)(?<![a-z0-9])\d{2}(?:-[a-z0-9]{4,7}){5,}(?![a-z0-9-])"),
    re.compile(r"(?i)(?<![a-z0-9])(?:[a-z0-9]{5}-){4}[a-z0-9]{5}(?![a-z0-9-])"),
    re.compile(r"[0-9a-fA-F]{32,}"),
)

_BASE64_RUN = re.compile(r"[A-Za-z0-9+/_-]{32,}={0,2}")

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

_ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?Z?)?")

_IBAN_LENGTHS = dict((code[:2], int(code[2:])) for code in (
    "AD24 AE23 AL28 AT20 AZ28 BA20 BE16 BG22 BH22 BR29 BY28 CH21 CR22 CY28 CZ24 DE22 DK18 DO28 EE20 EG29 ES24 FI18 "
    "FO18 FR27 GB22 GE22 GI23 GL18 GR27 GT28 HR21 HU28 IE22 IL23 IQ23 IS26 IT27 JO30 KW30 KZ20 LB28 LC32 LI21 LT20 "
    "LU20 LV21 LY25 MC27 MD24 ME22 MK19 MR27 MT31 MU30 NL18 NO15 PK24 PL28 PS29 PT25 QA29 RO24 RS22 SA24 SC31 SE24 "
    "SI19 SK24 SM27 ST25 SV28 TL23 TN24 TR26 UA29 VA22 VG24 XK20").split())

_IBAN_CANDIDATE = re.compile(r"(?i)\b[A-Z]{2}\d{2}(?:[ ./-]*[A-Z0-9]){11,30}\b")

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.+-]+")

_CREDIT_CARD_RE = re.compile(r"\b\d{13,19}\b")

_HETU_RE = re.compile(r"(?<!\d)[0-3]\d[01]\d\d{2}[ ./]*[+\-A-FYXWVU][ ./]*\d{3}[0-9A-Y](?!\d)")

_Y_TUNNUS_RE = re.compile(r"\b\d{7}-\d\b")

# Count digits, rather than separators: the former expression counted spaces
# and dashes, so e.g. a sequence of five one-digit build counters was treated
# as a phone number. Shorter candidates remain protected when explicitly
# labeled as a phone or when they have an international '+' prefix.
_PHONE_RE = re.compile(
    r"(?i)(?:\+\d(?:[\s-]*\d){5,}"
    r"|(?<!\w)(?:phone|tel(?:ephone)?|puhelin)(?!\w)\s*"
    r"(?:[:=#]|\bis\b|\bon\b)?\s*\+?\d(?:[\s-]*\d){4,}"
    r"|\d(?:[\s-]*\d){6,})"
)

# Task/branch identifiers and CI run numbers are not themselves phone fields.
# Mask them only for phone detection; all secret, HETU, email and IBAN checks
# still see the original text. A labeled or international phone is checked
# first, including when its spelling resembles an identifier.
_PHONE_EXPLICIT_RE = re.compile(
    r"(?i)(?:\+\d(?:[\s./()-]*\d){5,}"
    r"|(?<!\w)(?:phone|tel(?:ephone)?|puhelin)(?!\w)\s*"
    r"(?:[:=#-]|\bis\b|\bon\b)?\s*\+?\d(?:[\s./()-]*\d){4,})"
)
_NUMERIC_IDENTIFIER_RE = re.compile(
    r"(?i)\b(?:task(?:_id)?|branch(?:_name)?)(?!\w)\s*[:=#]?\s*"
    r"[A-Za-z][A-Za-z0-9]*(?:[-_/][A-Za-z0-9]+)+\b"
)
# An unlabelled task identifier may carry a compact date, e.g. build-fix-20261214.
# Exempt only the date-shaped component in an identifier with an alphabetic
# prefix. Explicit phone fields and all other structured detectors still check
# the original text; the exempted digits are removed from retained text below.
_DATED_TASK_IDENTIFIER_RE = re.compile(
    r"(?i)(?<!\w)(?P<prefix>[a-z][a-z0-9]*[-_/](?:[a-z0-9]+[-_/])*)"
    r"(?P<date>(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))"
    r"(?P<suffix>[-_/]\d{1,6}(?!\d))?"
    r"(?=$|[-_/]|\W)"
)
# Apply the more expensive identifier pattern only to individual words that
# contain a date candidate. An adversarial separator chain would otherwise
# cause repeated backtracking; refuse such a candidate rather than weaken the
# phone or secret checks or return a partial projection.
_DATED_TASK_DATE_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?!\d)"
)
_DATED_TASK_MAX_SEPARATORS = 64
# Only these fixed public terms can be reconstructed from an otherwise
# redacted dated identifier. Unknown segments are never emitted: an arbitrary
# prefix may contain a credential even when it has no recognizable key prefix.
_DATED_TASK_SAFE_WORDS = frozenset({
    'agent', 'audit', 'bridge', 'build', 'codex', 'content', 'event', 'fix',
    'index', 'lane', 'lead', 'memory', 'mind', 'numeric', 'owner', 'policy',
    'production', 'projection', 'query', 'reader', 'reboot', 'release', 'run',
    'runtime', 'semantic', 'source', 'startup', 'synthetic', 'task', 'thin',
    'tools', 'validate', 'work',
})


def _safe_dated_task_words(match):
    parts = re.findall(r'[A-Za-z0-9]+', match.group('prefix'))
    safe = [part.lower() for part in parts if part.lower() in _DATED_TASK_SAFE_WORDS]
    if len(safe) != len(parts):
        safe.append('token-redacted')
    safe.append('date-redacted')
    return ' '.join(safe)


def _dated_task_candidate(word):
    if _DATED_TASK_DATE_RE.search(word) is None:
        return False
    if sum(word.count(separator) for separator in '-_/') > _DATED_TASK_MAX_SEPARATORS:
        raise _Drop('oversize')
    return True


def _redact_dated_task_tokens(text):
    # A match can be embedded in a larger token. Reconstruct the entire token
    # from the fixed vocabulary so an unknown prefix or suffix cannot escape
    # the long-token redactor after the dated portion has been split up.
    def replace(word):
        value = word.group()
        if not _dated_task_candidate(value):
            return value
        match = _DATED_TASK_IDENTIFIER_RE.search(value)
        return _safe_dated_task_words(match) if match is not None else value
    return re.sub(r'\S+', replace, text)


def _mask_dated_tasks_for_phone(text):
    def replace(word):
        value = word.group()
        if not _dated_task_candidate(value):
            return value
        return _DATED_TASK_IDENTIFIER_RE.sub(lambda match: match.group('prefix') + 'date-redacted', value)
    return re.sub(r'\S+', replace, text)


_CI_RUN_RE = re.compile(r"(?i)\b(?:ci\s+)?run\s*(?:(?:id|number)\s*)?[:=#]?\s*(?:[1-9]\d{10,11}|1\d{9})\b")
_LOCAL_PHONE_RE = re.compile(r"(?<!\d)0(?:[\s_-]*\d){8,}")
_LOCAL_SEPARATED_PHONE_RE = re.compile(r"(?<!\d)0(?:[\s_./()-]*\d){8,}")
_TECH_DOTTED_VERSION_RE = re.compile(
    r"(?i)(?<!\w)(?:v|version\s*[:=]?\s*v?)\d+(?:\.\d+){2,}\b"
)
_PHONE_FIELD_RE = re.compile(r"(?i)\b(?:phone|tel(?:ephone)?|puhelin)\s*[:=#]")


def _contains_phone(text):
    if _PHONE_EXPLICIT_RE.search(text) or _LOCAL_PHONE_RE.search(text):
        return True
    # A version-labeled dotted identifier is still redacted from retained text
    # below; skipping it only here avoids classifying technical versions as a
    # newly introduced dotted local phone. Existing phone checks stay intact.
    if _LOCAL_SEPARATED_PHONE_RE.search(_TECH_DOTTED_VERSION_RE.sub(' version ', text)):
        return True
    # An explicitly named phone field retains its whole value for detection,
    # even if it contains what otherwise looks like a task or branch label.
    for field in _PHONE_FIELD_RE.finditer(text):
        if _PHONE_RE.search(text[field.end():]):
            return True
    without_ids = _NUMERIC_IDENTIFIER_RE.sub(" identifier ", text)
    without_ids = _mask_dated_tasks_for_phone(without_ids)
    without_ids = _CI_RUN_RE.sub(" run identifier ", without_ids)
    return _PHONE_RE.search(without_ids) is not None

_PERSONAL = (_EMAIL_RE, _CREDIT_CARD_RE, _HETU_RE, _Y_TUNNUS_RE)

_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")

_LOCAL_PATH = (re.compile(r"[A-Za-z]:[\\/][^\s:]*(?:[ \t][^\s\\/:]+)+[\\/][^\s]*"),
               re.compile(r"[A-Za-z]:[\\/][^\s]*"), re.compile(r"\\\\[^\s]+"),
               re.compile(r"(?<![^\s(\"'])(?:~|/)[\w.-]*(?:/[\w.-]+)+/?"))

_AMBIGUOUS_PROFILE = re.compile(r"(?i)[a-z]:[\\/]users[\\/][^\s\\/]+[ \t]+[a-z][^\s\\/]*")

_AMBIGUOUS_TERMINAL_PATH = re.compile(r"(?i)[a-z]:[\\/][^\s]+[ \t]+[^\s]+$")

_AMBIGUOUS_SPACED_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|(?<!\S)(?:~/|/))[^\s]*[ \t]+[A-Z][A-Za-z]+")

_OWNER_HEX = re.compile(r"(?i)(?<![a-z0-9])(?:[a-z0-9]+_)*owner\s*[:=]\s*[0-9a-f]{32,}")

class ContentRefused(ValueError):
    """One fixed reason token; never the offending value."""

class _Drop(Exception):
    def __init__(self, token):
        super().__init__(token)
        self.token = token

def _refuse(token):
    raise ContentRefused(token)

def encode_text(text):
    """NFC text to the lane output alphabet; refuses any character outside the BMP or any non-text."""
    if type(text) is not str:
        _refuse("encoding")
    out = []
    for char in unicodedata.normalize("NFC", text):
        if char in _VERBATIM:
            out.append(char)
        elif ord(char) <= 0xFFFF and not 0xD800 <= ord(char) <= 0xDFFF:
            out.append("_%04x" % ord(char))
        else:
            _refuse("encoding")
    return "".join(out)

def decode_text(encoded):
    """Strict inverse of ``encode_text``: only the output alphabet, only canonical escapes."""
    if type(encoded) is not str or not encoded:
        _refuse("encoding")
    out, index = [], 0
    while index < len(encoded):
        char = encoded[index]
        if char != "_":
            if char not in _VERBATIM:
                _refuse("encoding")
            out.append(char)
            index += 1
            continue
        match = _ESCAPE.match(encoded, index)
        if match is None:
            _refuse("encoding")
        decoded = chr(int(match.group(1), 16))
        if decoded in _VERBATIM or 0xD800 <= ord(decoded) <= 0xDFFF:
            _refuse("encoding")
        out.append(decoded)
        index = match.end()
    return "".join(out)

def _normalize(text, limit):
    if type(text) is not str:
        raise _Drop("encoding")
    if len(text) > limit:
        raise _Drop("oversize")
    try:
        text.encode("utf-8", "strict")
    except UnicodeError:
        raise _Drop("encoding") from None
    text = "".join(char for char in text if unicodedata.category(char) != "Cf")
    text = unicodedata.normalize("NFKC", text)
    text = "".join(char for char in text if unicodedata.category(char) != "Cf")
    if len(text) > limit:
        raise _Drop("oversize")
    chars = []
    for char in text:
        if char.isspace():
            chars.append(" ")
        elif unicodedata.category(char) in ("Cc", "Cs", "Co", "Cn"):
            raise _Drop("encoding")
        else:
            chars.append(char)
    return " ".join("".join(chars).split())

def _base64_secret(text):
    for match in _BASE64_RUN.finditer(text):
        run = match.group(0)
        if re.fullmatch(r"[0-9a-fA-F]{32,}", run):
            continue  # Hex is independently screened or replaced; never retained.
        if any(c.isdigit() for c in run) and any(c.isupper() for c in run) and any(c.islower() for c in run):
            return True
    return False

def _redact_sensitive_runs(text, *, include_urls=False):
    """Replace the union of matches found on the same original text."""
    spans = []
    words = list(re.finditer(r"\S+", text))
    for word in words:
        if len(word.group()) >= 16:
            label = "hex-redacted" if re.fullmatch(r"[0-9a-fA-F]{32,}", word.group()) else "token-redacted"
            spans.append((word.start(), word.end(), label))
    for left, right in zip(words, words[1:]):
        if len(left.group()) >= 16 and len(right.group()) >= 16:
            spans.append((left.start(), right.end(), "token-redacted"))
    for match in _BASE64_RUN.finditer(text):
        label = "hex-redacted" if re.fullmatch(r"[0-9a-fA-F]{32,}", match.group()) else "token-redacted"
        spans.append((match.start(), match.end(), label))
    if include_urls:
        spans.extend((match.start(), match.end(), "url") for match in _URL.finditer(text))
    spans.sort()
    merged = []
    for start, end, label in spans:
        if merged and start < merged[-1][1]:
            left, right, old_label = merged[-1]
            merged[-1] = (left, max(right, end), old_label if label == old_label else "token-redacted")
        else:
            merged.append((start, end, label))
    out, position = [], 0
    for start, end, label in merged:
        out.extend((text[position:start], label))
        position = end
    out.append(text[position:])
    return "".join(out)

def _redact_context_numbers(text):
    """Remove ambiguous numeric components from the actual retained text.

    Applied only after original-text credential, identifier, sealed, personal,
    explicit phone and route screening. CI's narrow 10-digit exception starts
    with 1; other ambiguous values remain refused rather than reclassified.
    """
    def redact(match):
        return re.sub(r"\d(?:[\s_-]*\d){6,}", "number-redacted", match.group(0))
    text = _redact_dated_task_tokens(text)
    text = _NUMERIC_IDENTIFIER_RE.sub(redact, text)
    text = _CI_RUN_RE.sub(redact, text)
    return _TECH_DOTTED_VERSION_RE.sub(
        lambda match: _LOCAL_SEPARATED_PHONE_RE.sub('number-redacted', match.group(0)), text)


def _iban(text):
    """An IBAN of a registered country at exactly its ISO 13616 length with a valid mod-97 sum. The greedy candidate
    may run into the next words, so only its country-length prefix is checked."""
    for match in _IBAN_CANDIDATE.finditer(text):
        value = re.sub(r"[ ./-]+", "", match.group(0)).upper()
        size = _IBAN_LENGTHS.get(value[:2])
        if size is not None and len(value) >= size:
            candidate = value[:size]
            digits = "".join(str(int(c, 36)) for c in candidate[4:] + candidate[:4])
            if int(digits) % 97 == 1:
                return True
    return False

def _script(text):
    latin = other = False
    for char in text:
        category = unicodedata.category(char)
        if category.startswith("L"):
            if unicodedata.name(char, "").startswith("LATIN"):
                latin = True
            else:
                other = True
        elif category == "Nd" and not char.isascii():
            other = True
        if ord(char) > 0xFFFF:
            raise _Drop("encoding")
    if other:
        raise _Drop("mixed_script" if latin else "encoding")

def _screen(text, *, redact_hex=False, identifier_policy=None):
    """The detectors, in order, on one normalized text; raises ``_Drop`` with the first matching class."""
    path_text = lowered = phone_text = None
    try:
        patterns = _CREDENTIAL[:-1] if redact_hex else _CREDENTIAL
        if any(pattern.search(text) for pattern in patterns) or (not redact_hex and _base64_secret(text)) or _OWNER_HEX.search(text):
            raise _Drop("credential")
        # Check original credentials before masking URLs for path screening.
        path_text = _URL.sub("url", text)
        if (_AMBIGUOUS_PROFILE.search(path_text) or _AMBIGUOUS_TERMINAL_PATH.search(path_text)
                or _AMBIGUOUS_SPACED_PATH.search(path_text)):
            raise _Drop("personal")
        lowered = text.lower()
        if _UUID.search(text) or identifier_policy.contains(text):
            raise _Drop("identifier")
        if any(marker in lowered for marker in SEALED_MARKERS) or _has_marker(text):
            raise _Drop("sealed")
        phone_text = _CREDENTIAL[-1].sub("hex-redacted", text) if redact_hex else text
        if (any(pattern.search(text) for pattern in _PERSONAL) or _iban(text)
                or _contains_phone(_ISO_TIME.sub(" ", phone_text))):
            raise _Drop("personal")
        if redact_hex:
            text = _redact_sensitive_runs(text)
        lowered = text.lower()
        if _UUID.search(text) or identifier_policy.contains(text):
            raise _Drop("identifier")
        if (any(pattern.search(text) for pattern in _PERSONAL) or _iban(text)
                or _contains_phone(_ISO_TIME.sub(" ", text))):
            raise _Drop("personal")
        if any(marker in lowered for marker in SEALED_MARKERS) or _has_marker(text):
            raise _Drop("sealed")
        _script(text)
    finally:
        text = identifier_policy = path_text = lowered = phone_text = None

def _replace_locations(text):
    text = _URL.sub("url", text)
    for pattern in _LOCAL_PATH:
        text = pattern.sub("local-path", text)
    if "\\" in text or re.search(r"(?i)(?<![a-z0-9])[a-z]:[\\/]", text):
        raise _Drop("personal")
    return " ".join(text.split())

def _classify_with_policy(raw_text, limit, policy):
    token = encoded = text = None
    try:
        text = _normalize(raw_text, limit)
        if not text:
            raise _Drop("empty")
        _screen(text, redact_hex=True, identifier_policy=policy)
        text = _redact_context_numbers(text)
        text = _redact_sensitive_runs(text, include_urls=True)
        text = _replace_locations(text)
        if not text:
            raise _Drop("empty")
        _screen(text, identifier_policy=policy)
        encoded = encode_text(text)
        if _UUID.search(encoded) or any(pattern.search(encoded) for pattern in _CREDENTIAL[-1:]):
            raise _Drop("credential")
    except _Drop as exc:
        token = exc.token if exc.token in DROP_TOKENS else "unknown"
    except ContentRefused:
        token = "encoding"
    except Exception:
        token = "unknown"
    finally:
        raw_text = text = policy = None
    if token is not None:
        return "DROP", token
    return "KEEP", encoded

def chunk(encoded, limit=MAX_CHUNK_CHARS):
    """Chunks of at most ``limit`` characters on spaces; an over-long word splits between characters only."""
    units = []
    for word in encoded.split(" "):
        pieces, index = [], 0
        while index < len(word):
            step = 5 if word[index] == "_" else 1
            pieces.append(word[index:index + step])
            index += step
        units.append(pieces)
    chunks, current = [], ""
    for pieces in units:
        word = "".join(pieces)
        candidate = word if not current else current + " " + word
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(word) <= limit:
            current = word
            continue
        part = ""
        for piece in pieces:
            if len(part) + len(piece) > limit:
                chunks.append(part)
                part = ""
            part += piece
        current = part
    if current:
        chunks.append(current)
    return chunks

_SCHEMA = "wd.mind-identifier-policy.v1"

_TAG = re.compile(r"[0-9a-f]{64}\Z")

class PolicyRefused(ValueError):
    """Fixed-token refusal; input material is never included."""

def _identifier_refuse():
    raise PolicyRefused("policy_identifier_refused") from None

def _normalize_identifier(text):
    normalized = chars = char = category = None
    try:
        normalized = unicodedata.normalize("NFKC", text).casefold()
        chars = []
        for char in normalized:
            category = unicodedata.category(char)
            if category == "Cf":
                continue
            if category.startswith("C") and not char.isspace():
                raise ValueError()
            chars.append(char)
        return " ".join("".join(chars).split())
    finally:
        text = normalized = chars = char = category = None

class IdentifierPolicy:
    """Immutable match interface; callers must not log or serialize its state."""

    __slots__ = ("__values",)

    def __init__(self, values):
        try:
            object.__setattr__(self, "_IdentifierPolicy__values", tuple(values))
        finally:
            self = values = None

    def __setattr__(self, name, value):
        raise AttributeError("immutable")

    def __repr__(self):
        return "<IdentifierPolicy private>"

    def contains(self, text):
        normalized = value = None
        try:
            if type(text) is not str:
                _identifier_refuse()
            normalized = _normalize_identifier(text)
            for value in self.__values:
                if value in normalized:
                    return True
            return False
        finally:
            self = text = normalized = value = None

def _load_identifier_policy(policy_bytes, key, expected_tag, *, allow_empty_v2=False):
    """Validate the pinned private policy; v2 is complete-all-tasks only."""
    document = values = item = normalized = actual = None
    try:
        if (type(allow_empty_v2) is not bool
                or type(policy_bytes) is not bytes or not 0 < len(policy_bytes) <= 65536
                or type(key) is not bytes or not 32 <= len(key) <= 1024
                or type(expected_tag) is not str or _TAG.fullmatch(expected_tag) is None):
            _identifier_refuse()
        actual = hmac.new(key, policy_bytes, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(actual, expected_tag):
            _identifier_refuse()
        document = json.loads(policy_bytes.decode("utf-8"), object_pairs_hook=_unique_pairs)
        if (type(document) is not dict or set(document) != {"schema", "identifiers"}
                or type(document["identifiers"]) is not list):
            _identifier_refuse()
        v1 = document["schema"] == _SCHEMA and 1 <= len(document["identifiers"]) <= 256
        v2 = (allow_empty_v2 and document["schema"] == "wd.mind-identifier-policy.v2"
              and document["identifiers"] == [])
        if not (v1 or v2):
            _identifier_refuse()
        values = []
        for item in document["identifiers"]:
            if type(item) is not str:
                _identifier_refuse()
            normalized = _normalize_identifier(item)
            if (not 3 <= len(normalized) <= 128 or normalized != normalized.strip()
                    or any(unicodedata.category(c).startswith("C") for c in normalized)
                    or normalized in values):
                _identifier_refuse()
            values.append(normalized)
        return IdentifierPolicy(values)
    except Exception:
        pass
    finally:
        document = values = item = normalized = actual = None
        policy_bytes = key = expected_tag = None
    # Raise outside the handler so the original parse exception and its input
    # are not reachable through __context__. Clear sensitive locals first.
    _identifier_refuse()


# Verification/resolution boundary. These schemas are intentionally distinct
# from the historical v1 decisions that excluded all review discussion.
_COMBINED_SCHEMA = "wd.mind-content-memory-projection.v2"
_MESSAGE_SCHEMA = "wd.bridge-mind-content-projection.v2"
_DECISION_SCHEMA = "wd.mind-content-route-decision.v2"
_ROUTE_SCOPE = "wd.q4-shared-projected-events.v1"
_ALL_TASK_SCOPE_SCHEMA = "wd.mind-task-scope.v1"
_ALL_TASK_DECISION_SCHEMA = "wd.mind-content-route-decision.v3"
_ALL_TASK_COMBINED_SCHEMA = "wd.mind-content-memory-projection.v3"
_ALL_TASK_MESSAGE_SCHEMA = "wd.bridge-mind-content-projection.v3"
_ALL_TASK_ROUTE_SCOPE = "wd.mind-all-task-projected-events.v1"
_ALL_TASK_MAX_PREFIX_BYTES = 1024 * 1024 * 1024
_COMPLETE_SOURCE_PREFIX_BYTES = 10 * 1024**3
# The eager path retains parsed rows and screened projections. This estimate
# is not an RSS guarantee. It was 40 (a rounded ~36x dense synthetic input).
# Measured on the real log: the installed owner's first start to ready on
# 2026-11-25 peaked at 1455.6 MB commit against about 218.5 MB of source,
# about 6.7x (operator run record 2185-run01, observer recording; the model
# worker's memory is separate and does not scale with the source). Rule:
# twice the larger measured peak. 16 covers the first start (13.4); a
# refresh, with an old and a new index alive, is estimated, not measured.
# Limit 640 MiB (2026-11-26, Mind train 2 item 3). Denser input than the real
# log can exceed the estimate; a measured runtime memory check is a later item.
_EAGER_MEMORY_BUDGET_BYTES = 10 * 1024**3
_EAGER_MEMORY_BYTES_PER_SOURCE_BYTE = 16
_ALL_TASK_MAX_RECORDS = 65536
# Separate from the serialized-projection and semantic-query limits below.
# The bounded increase covers the 35,195,141-byte wide-policy diagnostic;
# different source snapshots and operator policies may still refuse.
_ALL_TASK_MAX_RECORD_BYTES = 40 * 1024 * 1024
_RELEASE_TASK_LIST_SHA256 = "40e04e7002050b66085f8eff5723feb73e5f62a26910fe73405ab59e5ee5b765"
_ALL_TASK_SCOPE_BYTES = b'{"mode":"all_tasks","schema":"wd.mind-task-scope.v1"}'
_ALL_TASK_SCOPE_SHA256 = "ddd82fe77e79d296aa084eea19200a600442aa4462633648c946465713bc8425"
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}\Z")
_GENERATION = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_FLEET_LANES = frozenset(("codex-lead-1", "codex-tools-1", "fable-5", "claude-rco-1", "claude-rco-2"))
_WORKER_LANES = frozenset(("gemini-build-1", "grok-build-1"))
_LANES = _FLEET_LANES | _WORKER_LANES
_BUILD_LANES = _LANES - {"claude-rco-1", "claude-rco-2"}
_TYPES = frozenset(("message", "wake_request", "handoff", "test", "claim", "release", "done", "milestone",
                    "status", "progress"))
_STATUSES = frozenset(("none", "requested", "answered", "milestone", "info", "in_progress", "handoff", "done",
                       "active", "delivered", "blocked", "released"))
_ALL_TASK_ADDITIONAL_STATUSES = frozenset(("completed", "open", "superseded", "cancelled", "fyi"))
# Known bridge decision vocabulary is observational content only, not a gate
# verdict or proof of approver authority. It applies solely to all-task build
# lane decisions; routing and content/privacy screens still run independently.
_ALL_TASK_DECISION_STATUSES = frozenset((
    "build_consensus_pass", "approved", "rejected", "approved_ci_green", "build_consensus",
    "concur", "concurred", "agree", "agreed", "rco_pass", "rco_pass_pending_ci",
    "no_changes_requested", "operator_sign", "changes_requested", "finding", "veto", "hold",
    "changes_requested_resolved", "changes_requested_cleared", "changes_requested_retracted",
    "block_retracted", "received", "concurrence", "acknowledged",
))
_ROUTING_KEYS = frozenset(("to", "to_list", "recipient", "recipients", "recipient_agent", "target", "target_agent",
                         "target_agents", "destination", "destinations", "audience", "reply_to", "expected_responders",
                         "responders", "targets", "target_list", "recipient_agents", "recipient_list", "cc", "bcc",
                         "addressee", "addressees", "send_to"))
_RCO_NAME = re.compile(r"rco", re.IGNORECASE)
_INPUT_KEYS = frozenset(("enabled", "messages", "documents", "decision_bytes", "decision_sha256", "policy_bytes",
                        "policy_sha256", "roster_bytes", "roster_sha256", "approved_tasks_bytes", "approved_tasks_sha256",
                        "identifier_policy_binding"))
_MESSAGE_KEYS = frozenset(("source_path", "generation_path", "end_cursor", "policy_bytes", "policy_sha256"))
_POLICY_KEYS = frozenset(("schema", "lanes", "types", "approved_tasks", "removed_source_refs", "max_message_chars",
                         "max_chunk_chars"))
_DECISION_KEYS = frozenset(("schema", "decision", "projection_schema", "scope", "content_module_sha256",
                           "message_module_sha256", "doc_module_sha256", "nonreview_policy_sha256", "roster_sha256",
                           "message_policy_sha256", "doc_policy_sha256", "source_prefix", "message_projection_schema",
                           "review_signal_excluded", "approved_tasks_sha256", "identifier_policy_hmac"))
# Required only for an explicitly approved split, preserving intact bundles.
_HISTORY_CODE = "tools/wd_mind_history_prefix_readonly.py"
_HISTORY_SHA256 = "8e0aadbcaa73584cc171adbd488140f6e950fda40561eb7048ac18637820a68d"
# Required only for an explicitly approved rolling-segment chain split.
_CHAIN_SEGMENT_CODE = "tools/bridge_segment_chain.py"
_CHAIN_SOURCE_CODE = "tools/bridge_chain_source.py"
_CHAIN_PINS = {
    _CHAIN_SEGMENT_CODE: "5b2acce3499685133b77e3c325ad307ccf1f6bd14f11ffca2014ab177e8e3928",
    _CHAIN_SOURCE_CODE: "fdc993bbb2422edcce2a23d11e6642e44a1a8bc4b3c6140caae9c647c011f8ae",
}
_REQUIRED_CODE = {
    "tools/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "tools/wd_bridge_mind.py": "8555bd3fda512078ba61e3638af7f17ba3de55be11e126f6a7740ae140a67211",
    "waggledance/core/bridge_log_reader.py": "d6cae459120a3c1de54b40913ee73dcbcc0f71d6847c795ac3d6119dea4fcb79",
    "tools/wd_mind_content_prefix_readonly.py": "264696c1c315e0a87304330fd83829f3bf102ca2c538a69656e193aa127a4dd3",
    "tools/wd_mind_absent_generation_prefix_readonly.py": "343059a7baa1632c5165e6111ff3f2a7fc2c0b0cc397c140ca8fdc4e454233ff",
    "tools/bridge_compact_view.py": "f1108c4e52d7abd5bbc73333664e30a409d01e9da504267b00ba562f73e8d18f",
    "waggledance/__init__.py": "a48c64790f6d239f53960e5011fe87129555d7978197e9f0d0b43ef3b93d5e82",
    "waggledance/core/__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
}
_MAX_CONTROL_BYTES = 65536
_MAX_PROJECTION_BYTES = 64 * 1024 * 1024


class ContentQueryRefused(ValueError):
    """The public fixed-token refusal; no caller or source text is emitted."""


def _deny():
    raise ContentQueryRefused("content_query_refused") from None


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _serialized(value):
    return json.dumps(value, sort_keys=True, indent=1, allow_nan=False).encode("utf-8")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def _bad_constant(_):
    raise ValueError("non_json_number")


def _hex(value):
    return type(value) is str and _HEX64.fullmatch(value) is not None


def _pinned(data, digest, limit=_MAX_CONTROL_BYTES):
    if (type(data) is not bytes or not 0 < len(data) <= limit or not _hex(digest)
            or not hmac.compare_digest(_sha(data), digest)):
        raise ValueError("invalid_pin")
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)


def _bounded_source_bytes(path, limit=2 * 1024 * 1024, *, allow_empty=False):
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit or (not data and not allow_empty):
        raise ValueError("code_over_budget")
    return data


def module_sha256s():
    """The v2 roles live in this one file, including the closed document guard.

    Each field binds these extraction bytes, not an old module or approval.
    Dependency bytes are separately held at the unchanged b3/main baseline.
    This is code consistency, not loaded-code or publisher authentication.
    """
    digest = None
    failed = False
    try:
        digest = _sha(_bounded_source_bytes(Path(__file__)))
    except Exception:
        failed = True
    if failed:
        _deny()
    return {"content_module_sha256": digest, "message_module_sha256": digest, "doc_module_sha256": digest}


def _check_code():
    root = Path(__file__).resolve().parents[1]
    for relative, digest in _REQUIRED_CODE.items():
        if not hmac.compare_digest(_sha(_bounded_source_bytes(root / relative, allow_empty=True)), digest):
            raise ValueError("dependency_changed")


def _pinned_dependency(name, relative, entrypoints):
    """Reject provably wrong import origins before invoking a dependency.

    Origin/spec/function metadata and source hashes do not authenticate a
    hostile interpreter, same-path bytecode, mutable globals or same-user
    races. There is no reload or fallback to an unverified alternate module.
    """
    expected = (Path(__file__).resolve().parents[1] / relative).resolve()
    if relative == _HISTORY_CODE:
        digest = _HISTORY_SHA256
    elif relative in _CHAIN_PINS:
        digest = _CHAIN_PINS[relative]
    else:
        digest = _REQUIRED_CODE[relative]
    if not hmac.compare_digest(_sha(_bounded_source_bytes(expected)), digest):
        raise ValueError("dependency_changed")
    spec = importlib.util.find_spec(name)
    if spec is None or type(spec.origin) is not str or Path(spec.origin).resolve() != expected:
        raise ValueError("dependency_origin_mismatch")
    module = importlib.import_module(name)
    if type(module) is not ModuleType:
        raise ValueError("dependency_origin_mismatch")
    fields = module.__dict__
    loaded_spec = fields.get("__spec__")
    if (type(fields.get("__file__")) is not str or Path(fields["__file__"]).resolve() != expected
            or loaded_spec is None or type(loaded_spec.origin) is not str
            or Path(loaded_spec.origin).resolve() != expected):
        raise ValueError("dependency_origin_mismatch")
    for entry in entrypoints:
        function = fields.get(entry)
        if (type(function) is not FunctionType or function.__module__ != name
                or function.__globals__ is not fields
                or Path(function.__code__.co_filename).resolve() != expected):
            raise ValueError("dependency_callable_mismatch")
    if not hmac.compare_digest(_sha(_bounded_source_bytes(expected)), digest):
        raise ValueError("dependency_changed")
    return module


def _strings(value, check, *, minimum=0, maximum=4096):
    if (type(value) is not list or not minimum <= len(value) <= maximum
            or any(type(item) is not str or not check(item) for item in value)
            or len(set(value)) != len(value)):
        raise ValueError("invalid_set")
    return frozenset(value)


def _task(value):
    return _TASK.fullmatch(value) is not None and not any(word in value.casefold() for word in SEALED_MARKERS)


def _roster(document):
    if type(document) is not dict:
        raise ValueError("invalid_roster")
    keys = {"schema", "lanes", "tools_supervisor"}
    workers = []
    if document.get("schema") == "wd.mind-roster-snapshot.v2":
        keys.add("workers")
        workers = document.get("workers")
        if (type(workers) is not list or len(workers) != len(_WORKER_LANES)
                or any(type(entry) is not dict or set(entry) != {"agent", "agent_uuid"} for entry in workers)
                or [entry["agent"] for entry in workers] != sorted(_WORKER_LANES)):
            raise ValueError("invalid_worker_roster")
    elif document.get("schema") != "wd.q4-roster-snapshot.v1":
        raise ValueError("invalid_roster")
    if (set(document) != keys or type(document["lanes"]) is not list or len(document["lanes"]) != 4
            or type(document["tools_supervisor"]) is not dict):
        raise ValueError("invalid_roster")
    entries = document["lanes"] + [document["tools_supervisor"]] + workers
    result = {}
    for entry in entries:
        if (type(entry) is not dict or set(entry) not in ({"agent", "agent_uuid"}, {"agent", "agent_uuid", "role"})
                or type(entry["agent"]) is not str or entry["agent"] not in _LANES
                or ("role" in entry and (type(entry["role"]) is not str
                    or re.fullmatch(r"[a-z][a-z0-9-]{0,39}", entry["role"]) is None))):
            raise ValueError("invalid_roster")
        agent = entry["agent"]
        identity = entry["agent_uuid"]
        if (agent in result or type(identity) is not str
                or re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", identity) is None
                or identity in result.values()):
            raise ValueError("invalid_roster")
        result[agent] = identity
    projection_lanes = _FLEET_LANES - {"codex-tools-1"}
    if (document["tools_supervisor"]["agent"] != "codex-tools-1"
            or [entry["agent"] for entry in document["lanes"]] != sorted(projection_lanes)):
        raise ValueError("invalid_roster_lane_set")
    return result


def _bundle_roster(fleet, worker_bytes=None):
    """Project only pinned bridge identities into the read-only Mind roster."""
    def identity(entry):
        if (type(entry) is not dict or type(entry.get("agent")) is not str
                or type(entry.get("agent_uuid")) is not str):
            raise ValueError("invalid_roster")
        return {"agent": entry["agent"], "agent_uuid": entry["agent_uuid"]}

    if type(fleet) is not dict or type(fleet.get("lanes")) is not list:
        raise ValueError("invalid_roster")
    roster = {"schema": "wd.q4-roster-snapshot.v1",
              "lanes": sorted(map(identity, fleet["lanes"]), key=lambda item: item["agent"]),
              "tools_supervisor": identity(fleet.get("tools_supervisor"))}
    if worker_bytes is None:
        _roster(roster)
        return roster

    config = json.loads(worker_bytes.decode("utf-8-sig"), object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)
    if (type(config) is not dict or config.get("schema") != "wd.worker-lanes.v1"
            or type(config.get("enabled")) is not bool or type(config.get("lanes")) is not list
            or len(config["lanes"]) != len(_WORKER_LANES)):
        raise ValueError("invalid_worker_config")
    workers, mind_read = [], []
    for entry in config["lanes"]:
        workers.append(identity(entry))
        capabilities = entry.get("capabilities")
        if (entry.get("role") != "worker" or type(capabilities) is not list
                or any(type(item) is not str for item in capabilities)
                or len(set(capabilities)) != len(capabilities)):
            raise ValueError("invalid_worker_config")
        mind_read.append("mind_read" in capabilities)
    if any(mind_read) != all(mind_read):
        raise ValueError("inconsistent_worker_capabilities")
    extended = dict(roster, schema="wd.mind-roster-snapshot.v2",
                    workers=sorted(workers, key=lambda item: item["agent"]))
    _roster(extended)
    return extended if config["enabled"] and all(mind_read) else roster


def _message_policy(document, tasks, roster=_FLEET_LANES):
    if type(document) is not dict:
        raise ValueError("invalid_message_policy")
    schema = document.get("schema")
    all_tasks = tasks is None
    all_keys = (_POLICY_KEYS - {"approved_tasks"}) | {"task_scope"}
    keys = (_POLICY_KEYS if schema == "wd.mind-content-policy.v1" and not all_tasks else
            _POLICY_KEYS | {"approved_source_refs"} if schema == "wd.mind-content-policy.v2" and not all_tasks else
            all_keys if schema == "wd.mind-content-policy.v3" and all_tasks else None)
    if (keys is None or (set(document) != keys and
            not (all_tasks and set(document) == keys | {"approved_source_refs"}))):
        raise ValueError("invalid_message_policy")
    result = {
        "lanes": _strings(document["lanes"], lambda lane: lane in _BUILD_LANES and lane in roster,
                          minimum=1, maximum=len(_BUILD_LANES)),
        "types": _strings(document["types"], lambda kind: kind in (_TYPES | {"decision"} if all_tasks else _TYPES),
                          minimum=1, maximum=len(_TYPES) + (1 if all_tasks else 0)),
        "removed_source_refs": _strings(document["removed_source_refs"], _hex),
    }
    if all_tasks:
        if document["task_scope"] != "all_tasks":
            raise ValueError("invalid_task_scope")
        result["task_scope"] = "all_tasks"
    else:
        result["approved_tasks"] = _strings(document["approved_tasks"], _task, minimum=1, maximum=8)
        if not result["approved_tasks"] <= tasks:
            raise ValueError("task_widening")
    for name, low, high in (("max_message_chars", 1, MAX_MESSAGE_CHARS),
                            ("max_chunk_chars", MIN_CHUNK_CHARS, MAX_CHUNK_CHARS)):
        if type(document[name]) is not int or not low <= document[name] <= high:
            raise ValueError("invalid_budget")
        result[name] = document[name]
    if "approved_source_refs" in document:
        result["approved_source_refs"] = _strings(document["approved_source_refs"], _hex)
    return result


def _inputs(values, *, complete_source=False):
    # All policy/decision pins are checked before source prefix I/O, including
    # required private policy. Unknown fields or missing evidence refuse.
    if set(values) != _INPUT_KEYS or values["enabled"] is not True or values["documents"] is not None:
        raise ValueError("invalid_inputs")
    task_document = _pinned(values["approved_tasks_bytes"], values["approved_tasks_sha256"])
    all_tasks = (type(task_document) is dict and task_document ==
                 {"schema": _ALL_TASK_SCOPE_SCHEMA, "mode": "all_tasks"})
    if complete_source and not all_tasks:
        raise ValueError("complete_scope_required")
    if all_tasks:
        if _canonical(task_document) != values["approved_tasks_bytes"]:
            raise ValueError("noncanonical_task_scope")
        tasks = None
    else:
        tasks = _strings(task_document, _task, minimum=8, maximum=8)
    policy = _pinned(values["policy_bytes"], values["policy_sha256"])
    if all_tasks:
        policy_valid = policy == {"schema": "wd.q4-non-review-policy.v2", "task_scope": "all_tasks"}
    else:
        policy_valid = (type(policy) is dict and set(policy) == {"schema", "approved_tasks"}
                        and policy["schema"] == "wd.q4-non-review-policy.v1"
                        and _strings(policy["approved_tasks"], _task, minimum=8, maximum=8) == tasks)
    if not policy_valid:
        raise ValueError("invalid_task_policy")
    roster_document = _pinned(values["roster_bytes"], values["roster_sha256"])
    roster = _roster(roster_document)
    if not hmac.compare_digest(_canonical(roster_document), values["roster_bytes"]):
        raise ValueError("noncanonical_roster")
    messages = values["messages"]
    if type(messages) is not dict or set(messages) != _MESSAGE_KEYS:
        raise ValueError("invalid_message_source")
    message_policy = _message_policy(_pinned(messages["policy_bytes"], messages["policy_sha256"]), tasks, roster)
    binding = values["identifier_policy_binding"]
    if type(binding) is not tuple or len(binding) != 3:
        raise ValueError("missing_identifier_policy")
    private = _load_identifier_policy(*binding, allow_empty_v2=complete_source and all_tasks)
    decision = _pinned(values["decision_bytes"], values["decision_sha256"])
    if (type(decision) is not dict or set(decision) != _DECISION_KEYS
            or _canonical(decision) != values["decision_bytes"]
            or decision["schema"] != (_ALL_TASK_DECISION_SCHEMA if all_tasks else _DECISION_SCHEMA)
            or decision["decision"] != "enable_content_route"
            or decision["projection_schema"] != (_ALL_TASK_COMBINED_SCHEMA if all_tasks else _COMBINED_SCHEMA)
            or decision["scope"] != (_ALL_TASK_ROUTE_SCOPE if all_tasks else _ROUTE_SCOPE)
            or decision["message_projection_schema"] != (_ALL_TASK_MESSAGE_SCHEMA if all_tasks else _MESSAGE_SCHEMA)
            or decision["review_signal_excluded"] is not False or decision["doc_policy_sha256"] is not None):
        raise ValueError("invalid_decision")
    pins = dict(module_sha256s(), nonreview_policy_sha256=values["policy_sha256"],
                roster_sha256=values["roster_sha256"], message_policy_sha256=messages["policy_sha256"],
                approved_tasks_sha256=values["approved_tasks_sha256"], identifier_policy_hmac=binding[2])
    if any(not _hex(decision[name]) or not hmac.compare_digest(decision[name], digest)
           for name, digest in pins.items()):
        raise ValueError("decision_binding_mismatch")
    anchored = decision["source_prefix"]
    if (type(anchored) is not dict or set(anchored) != {"sha256", "offset", "generation"}
            or not _hex(anchored["sha256"]) or type(anchored["offset"]) is not int
            or anchored["offset"] <= 0
            or (not complete_source and anchored["offset"] >
                (_ALL_TASK_MAX_PREFIX_BYTES if all_tasks else 256 * 1024 * 1024))
            or not ((complete_source and anchored["generation"] is None)
                    or (type(anchored["generation"]) is str
                        and _GENERATION.fullmatch(anchored["generation"]) is not None))):
        raise ValueError("invalid_anchor")
    _check_code()
    # Imports only after the pinned dependency byte check. No native/model
    # modules, subprocesses or Q4 lane caller are involved in this slice.
    bridge = _pinned_dependency("waggledance.core.bridge_log_reader", "waggledance/core/bridge_log_reader.py",
                                ("_validate_cursor",))
    cursor = messages["end_cursor"]
    if (type(cursor) is not bridge.BridgeCursor or bridge._validate_cursor(cursor)
            or cursor.offset != anchored["offset"] or cursor.generation != anchored["generation"]
            or any(type(messages[name]) is not str or not Path(messages[name]).is_absolute()
                   for name in ("source_path", "generation_path"))):
        raise ValueError("invalid_source_cursor")
    return {"messages": messages, "policy": message_policy, "roster": roster, "private": private,
            "identifier_tag": binding[2], "decision": decision, "decision_sha256": values["decision_sha256"]}


def _unsafe_recipient(value):
    if type(value) is str:
        return _RCO_NAME.search(value) is not None
    if type(value) is list:
        return any(type(item) is not str or _RCO_NAME.search(item) is not None for item in value)
    return True


def _unsafe_responders(value, roster):
    if type(value) is not dict or not value:
        return True
    for lane, identity in value.items():
        if (type(lane) is not str or lane not in _BUILD_LANES or lane not in roster or type(identity) is not dict
                or set(identity) != {"agent_uuid", "run_id", "session_id"}):
            return True
        for key, item in identity.items():
            pattern = (r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}" if key == "agent_uuid"
                       else r"[A-Za-z0-9._:-]{1,128}")
            if type(item) is not str or re.fullmatch(pattern, item) is None or _RCO_NAME.search(item):
                return True
    return False


def _excluded_route(event, roster):
    if type(event.get("agent")) is not str or event["agent"] not in _BUILD_LANES or event["agent"] not in roster:
        return True
    if event.get("payload") is not None and type(event["payload"]) is not dict:
        return True
    stack = [event]
    count = 0
    while stack:
        value = stack.pop()
        count += 1
        if not (count & 0xFF):
            _check_idle_cancelled()
        if count > 65536:
            return True
        if type(value) is dict:
            for key, item in value.items():
                if type(key) is not str:
                    return True
                normalized = key.lower().replace("-", "_")
                if normalized == "expected_responders":
                    if _unsafe_responders(item, roster):
                        return True
                elif normalized in _ROUTING_KEYS and _unsafe_recipient(item):
                    return True
                if type(item) in (dict, list):
                    stack.append(item)
        elif type(value) is list:
            stack.extend(item for item in value if type(item) in (dict, list))
    return False


def _utc(value):
    if type(value) is not str:
        raise ValueError("invalid_time")
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("naive_time")
    return parsed.astimezone(dt.timezone.utc)


def _utc_text(value):
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _fields(event, policy, roster):
    if _excluded_route(event, roster):
        return None
    agent = event.get("agent")
    if agent not in policy["lanes"]:
        return "lane_not_allowed"
    if event.get("agent_uuid") != roster[agent]:
        return "agent_identity_mismatch"
    if type(event.get("type")) is not str or event["type"] not in policy["types"]:
        return "type_not_allowed"
    task = event.get("task_id")
    if (type(task) is not str or not _task(task) or
            (policy.get("task_scope") != "all_tasks" and task not in policy["approved_tasks"])):
        return "task_not_approved"
    status = event.get("status")
    all_tasks = policy.get("task_scope") == "all_tasks"
    decision_status = (all_tasks and event["type"] == "decision" and type(status) is str
                       and status in _ALL_TASK_DECISION_STATUSES)
    if status not in (None, "") and (type(status) is not str or (status not in _STATUSES
            and not (all_tasks and status in _ALL_TASK_ADDITIONAL_STATUSES) and not decision_status)):
        return "status_not_allowed"
    try:
        when = _utc(event.get("ts_utc")).replace(second=0, microsecond=0)
        available = when + dt.timedelta(seconds=60)
    except (ValueError, TypeError, OverflowError):
        return "time_invalid"
    visible_task = ("sha256:" + _sha(task.encode("utf-8")) if policy.get("task_scope") == "all_tasks" else task)
    fields = {"agent": agent, "type": event["type"], "task_id": visible_task,
              "ts_utc": _utc_text(when), "available": _utc_text(available)}
    if (all_tasks and status in _ALL_TASK_ADDITIONAL_STATUSES) or decision_status:
        fields["declared_status"] = status
    return fields


def _record(source_ref, fields, chunks, index):
    text = chunks[index]
    ref = _sha(_canonical({"text": text, "source": source_ref, "chunk": index}))
    return {"record_id": "content:" + ref, "kind": "event", "time_utc": fields["ts_utc"],
            "available_utc": fields["available"], "stored_text": text, "summary": text,
             "meta": {"agent": fields["agent"], "type": fields["type"], "task_id": fields["task_id"],
                      "text_encoding": "wd.content-text.v1",
                      **({"declared_status": fields["declared_status"]} if "declared_status" in fields else {})},
            "provenance": {"source_kind": "bridge_message", "event_ref": ref,
                           "ref_kind": "sha256_of_content_chunk_and_source", "canonical_event": False,
                           "source_event_ref": source_ref, "chunk_index": index, "chunk_count": len(chunks),
                           "tier": {"source_type": "bridge_event"}, "available_utc": fields["available"]}}


def _max_eager_source_bytes():
    return min(_COMPLETE_SOURCE_PREFIX_BYTES, _EAGER_MEMORY_BUDGET_BYTES // _EAGER_MEMORY_BYTES_PER_SOURCE_BYTE)


def _projection(context, *, complete_records=False, source_budget=None):
    _check_idle_cancelled()
    if complete_records and context["messages"]["end_cursor"].offset > _max_eager_source_bytes():
        raise ValueError("source_over_budget")
    prefix = _pinned_dependency("tools.wd_mind_content_prefix_readonly", "tools/wd_mind_content_prefix_readonly.py",
                                ("read_prefix_rows", "read_complete_prefix_rows"))
    source, policy = context["messages"], context["policy"]
    all_tasks = policy.get("task_scope") == "all_tasks"
    if _is_history(source["end_cursor"]):
        if not (all_tasks and complete_records):
            raise ValueError("history_scope")
        _, absent = _narrow_dependencies()
        with _open_split(context, source_budget) as stream:
            digest, rows = absent._scan(stream, source["end_cursor"].offset, None, history=True)
        if not hmac.compare_digest(digest, context["decision"]["source_prefix"]["sha256"]):
            raise ValueError("history_projection")
    elif all_tasks and complete_records and source["end_cursor"].generation is None:
        absent = _pinned_dependency("tools.wd_mind_absent_generation_prefix_readonly",
                                    "tools/wd_mind_absent_generation_prefix_readonly.py",
                                    ("_sidecar_absent", "read_complete_generationless_prefix_rows"))
        source_path = Path(source["source_path"])
        absent._sidecar_absent(source_path.with_name("events.chain.json"))
        absent._sidecar_absent(source_path.with_name("events.seal-intent.json"))
        args = (source["source_path"], source["generation_path"], source["end_cursor"],
                context["decision"]["source_prefix"]["sha256"])
        rows = (absent.read_complete_generationless_prefix_rows(*args) if source_budget is None else
                absent.read_complete_generationless_prefix_rows(*args, source_budget=source_budget))
        absent._sidecar_absent(source_path.with_name("events.chain.json"))
        absent._sidecar_absent(source_path.with_name("events.seal-intent.json"))
    elif all_tasks:
        if source_budget is not None:
            raise ValueError('source_budget_unsupported')
        rows = prefix.read_prefix_rows(source["source_path"], source["generation_path"], source["end_cursor"],
                                      context["decision"]["source_prefix"]["sha256"], None, scope="all_tasks_v1")
    else:
        if source_budget is not None:
            raise ValueError('source_budget_unsupported')
        rows = prefix.read_prefix_rows(source["source_path"], source["generation_path"], source["end_cursor"],
                                      context["decision"]["source_prefix"]["sha256"], set(policy["approved_tasks"]))
    _check_idle_cancelled()
    records, refused, record_bytes = [], {}, 0
    for ref in sorted(rows):
        _check_idle_cancelled()
        event = rows[ref]
        if not _hex(ref) or type(event) is not dict or not hmac.compare_digest(_sha(_canonical(event)), ref):
            raise ValueError("source_record_mismatch")
        if "approved_source_refs" in policy and ref not in policy["approved_source_refs"]:
            continue
        fields = _fields(event, policy, context["roster"])
        if fields is None:
            continue
        token = fields if type(fields) is str else None
        if token is None and ref in policy["removed_source_refs"]:
            token = "removed"
        if token is None:
            message = event.get("message")
            if message is None or message == "":
                token = "no_message"
            else:
                verdict, value = _classify_with_policy(message, policy["max_message_chars"], context["private"])
                if verdict != "KEEP":
                    token = value
        if token is not None:
            refused[token] = refused.get(token, 0) + 1
            continue
        chunks = chunk(value, policy["max_chunk_chars"])
        if not chunks or any(_OUTPUT.fullmatch(text) is None or _has_marker(text) for text in chunks):
            refused["encoding"] = refused.get("encoding", 0) + 1
            continue
        for index in range(len(chunks)):
            _check_idle_cancelled()
            record = _record(ref, fields, chunks, index)
            if all_tasks and not complete_records:
                record_bytes += len(_canonical(record))
                if len(records) >= _ALL_TASK_MAX_RECORDS or record_bytes > _ALL_TASK_MAX_RECORD_BYTES:
                    raise ValueError("projection_limit")
            records.append(record)
    _check_idle_cancelled()
    records.sort(key=lambda item: (item["time_utc"], item["provenance"]["source_event_ref"],
                                   item["provenance"]["chunk_index"]))
    _check_idle_cancelled()
    messages = {"schema": _ALL_TASK_MESSAGE_SCHEMA if all_tasks else _MESSAGE_SCHEMA,
                "authority": "none", "scope": "shared_content_projection_not_gate",
                "policy_sha256": source["policy_sha256"], "text_encoding": "wd.content-text.v1",
                "accepted": len(records), "refused": dict(sorted(refused.items())), "records": records,
                "authorship": "declared_roster_consistent", "review_signal_excluded": False,
                "identifier_policy_hmac": context["identifier_tag"]}
    return {"schema": _ALL_TASK_COMBINED_SCHEMA if all_tasks else _COMBINED_SCHEMA,
            "authority": "none", "scope": "wd.mind-content-events.v1",
            "messages": messages, "documents": None}


def _verified(snapshot):
    inputs = dict(snapshot)
    raw = inputs.pop("projection_bytes", None)
    digest = inputs.pop("projection_sha256", None)
    _pinned(raw, digest, _MAX_PROJECTION_BYTES)  # checked before source I/O
    context = _inputs(inputs)
    projection = _projection(context)
    if not hmac.compare_digest(_serialized(projection), raw):
        raise ValueError("snapshot_mismatch")
    # MATCH is source consistency only. A release/query caller is still
    # responsible for checking the independently authorized list bytes against
    # this fixed digest, plus its other authority and runtime tuple conditions.
    report = {"status": "MATCH", "projection_sha256": digest, "decision_sha256": context["decision_sha256"],
              "source_prefix": dict(context["decision"]["source_prefix"]), "doc_commit": None,
              "operator_scope_authorization": "UNKNOWN", "required_release_task_list_sha256":
                  None if context["policy"].get("task_scope") == "all_tasks" else _RELEASE_TASK_LIST_SHA256}
    return projection, context, report


def _verified_complete(snapshot, *, source_budget=None):
    """Re-derive and compare an explicit all-tasks snapshot without count caps.

    This is an in-memory consistency check, not sender authentication. A
    missing generation remains unknown; the pinned generationless reader
    checks sidecar absence rather than asserting continuity. Allocation errors
    and any difference refuse the complete result.
    """
    _check_idle_cancelled()
    if type(snapshot) is not dict:
        raise ValueError("invalid_snapshot")
    inputs = dict(snapshot)
    raw = inputs.pop("projection_bytes", None)
    digest = inputs.pop("projection_sha256", None)
    if type(raw) is not bytes or not raw or not _hex(digest) or not hmac.compare_digest(_sha(raw), digest):
        raise ValueError("invalid_projection_pin")
    context = _inputs(inputs, complete_source=True)
    _check_idle_cancelled()
    projection = (_projection(context, complete_records=True) if source_budget is None else
                  _projection(context, complete_records=True, source_budget=source_budget))
    _check_idle_cancelled()
    if not hmac.compare_digest(_serialized(projection), raw):
        raise ValueError("snapshot_mismatch")
    _check_idle_cancelled()
    report = {"status": "MATCH", "projection_sha256": digest,
              "decision_sha256": context["decision_sha256"],
              "source_prefix": dict(context["decision"]["source_prefix"]), "doc_commit": None,
              "operator_scope_authorization": "UNKNOWN", "required_release_task_list_sha256": None}
    return projection, context, report


def rederive_message_projection(**inputs):
    """Re-read the caller-anchored prefix and return only the screened v2 projection.

    This computes verification bytes in memory. It never writes a projection,
    memory, pointer, cursor, receipt or runtime state.
    """
    output = None
    succeeded = False
    stopped = False
    try:
        output = _projection(_inputs(inputs))
        succeeded = True
    except Exception as exc:
        stopped = _is_active_idle_cancel_error(exc)
    inputs = None
    if not succeeded:
        if stopped:
            raise ValueError("owner_stopping") from None
        _deny()
    return output


def rederive_complete_message_projection(**inputs):
    """Screen a complete pinned prefix in memory without a fixed record count.

    This is only a source-derived projection. It does not create or publish an
    index, load a model, authenticate senders or deliver startup context. All
    results are held in memory, so allocation failure refuses the entire result.
    The caller must use the explicit all-tasks policy and pinned route decision.
    """
    output = None
    succeeded = False
    stopped = False
    try:
        output = _projection(_inputs(inputs, complete_source=True), complete_records=True)
        succeeded = True
    except Exception as exc:
        stopped = _is_active_idle_cancel_error(exc)
    inputs = None
    if not succeeded:
        if stopped:
            raise ValueError("owner_stopping") from None
        _deny()
    return output


# Synthetic-first frozen semantic boundary. Providers are established by the
# caller; identity metadata is consistency evidence, not loaded-code authority.
# This module never constructs an encoder, imports a native backend or writes
# cache/lock/scratch state. Native/provider/runtime adoption requires its own
# independently authorized tuple.
_Q4_SOURCE_KEYS = _INPUT_KEYS | {"projection_bytes", "projection_sha256"}
_Q4_KEYS = _Q4_SOURCE_KEYS | {
    "descriptor_bytes", "descriptor_sha256", "memory_bytes", "memory_sha256",
    "cell_snapshots", "encoder_sha256", "runtime_revision", "encoder_provider",
    "encoder_binding_bytes", "encoder_binding_sha256", "index_provider",
    "index_binding_bytes", "index_binding_sha256", "stream",
}
_Q4_CELLS = frozenset(("general", "thermal", "energy", "safety", "seasonal", "math", "system", "learning"))
_Q4_PLACEMENT = {"message": "general", "milestone": "general", "progress": "general", "decision": "general",
                 "status": "system", "wake_request": "system", "handoff": "system",
                 "claim": "system", "release": "system", "done": "system", "test": "learning"}
_Q4_DIM = 384
_Q4_MAX_ROWS = 20000  # Additional availability bound, not a native allocation guarantee.
_Q4_BOUNDED_V3_MAX_ROWS = 65536
_Q4_BOUNDED_CHUNK_ROWS = 128
_Q4_BOUNDED_VECTOR_BYTES = 256 * 1024 * 1024
_Q4_TOTAL_BYTES = 512 * 1024 * 1024
_Q4_ARTIFACT_BYTES = 16 * 1024 * 1024
# Applies only to v3 meta/provenance, not logs or legacy v2. JSON expansion can
# consume substantially more memory than these byte counts; the aggregate and
# global row budgets are checked before v3 cell metadata is expanded.
_Q4_BOUNDED_V3_ARTIFACT_BYTES = 48 * 1024 * 1024
# Count containers, object keys and scalar values before JSON allocates them.
# The aggregate row preflight also bounds their sum across cells. Byte and node
# budgets bound inputs/objects, not total process RSS or provider allocations.
_Q4_V3_JSON_NODES_PER_ROW = 64
_Q4_V3_JSON_MAX_DEPTH = 16
_Q4_TOKEN = re.compile(r"[^\W_]{2,}", re.UNICODE)
_Q4_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def _q4_identity(value):
    if (type(value) is not dict or set(value) != {"model", "revision", "weights_sha256"}
            or value["model"] != "intfloat/multilingual-e5-small"
            or type(value["revision"]) is not str or not value["revision"]
            or len(value["revision"]) > 256 or not _hex(value["weights_sha256"])):
        raise ValueError("invalid_encoder_identity")
    return value


def _q4_bindings(encoder_binding, index_binding, identity=None):
    if type(encoder_binding) is not dict:
        raise ValueError("invalid_encoder_binding")
    own_identity = _q4_identity(encoder_binding.get("encoder"))
    if identity is None:
        identity = own_identity
    expected_policy = {"prefix": "query: ", "truncate_chars": 2000, "normalize": True,
                       "dtype": "float32", "dim": _Q4_DIM}
    if (type(encoder_binding) is not dict
            or set(encoder_binding) != {"schema", "encoder", "code_sha256", "query_policy"}
            or encoder_binding["schema"] != "wd.mind-readonly-encoder-binding.v1"
            or encoder_binding["encoder"] != identity
            or not _hex(encoder_binding["code_sha256"])
            or encoder_binding["query_policy"] != expected_policy
            or type(encoder_binding["query_policy"]) is not dict
            or type(encoder_binding["query_policy"].get("normalize")) is not bool
            or type(encoder_binding["query_policy"].get("dim")) is not int):
        raise ValueError("invalid_encoder_binding")
    if (type(index_binding) is not dict
            or set(index_binding) != {"schema", "index_type", "metric_type", "code_sha256"}
            or index_binding["schema"] != "wd.mind-readonly-index-binding.v1"
            or index_binding["index_type"] != "IndexFlatIP"
            or type(index_binding["metric_type"]) is not int or index_binding["metric_type"] != 0
            or not _hex(index_binding["code_sha256"])):
        raise ValueError("invalid_index_binding")


def _q4_controls(values):
    if type(values) is not dict or set(values) != _Q4_KEYS or values["enabled"] is not True:
        raise ValueError("invalid_semantic_inputs")
    # Both supported scopes are bound to independent fixed digests, rather than
    # trusting a self-reported hash or accepting an equivalent JSON document.
    # The decision, policy and module pins are independently checked by _inputs.
    tasks = values["approved_tasks_bytes"]
    digest = values["approved_tasks_sha256"]
    if type(tasks) is not bytes or not 0 < len(tasks) <= _MAX_CONTROL_BYTES:
        raise ValueError("operator_task_list_mismatch")
    if digest == _RELEASE_TASK_LIST_SHA256 and hmac.compare_digest(_sha(tasks), digest):
        scope = _ROUTE_SCOPE
        descriptor_schema = "wd.bridge-mind-q4-memory-descriptor.v2"
        projection_schema = _COMBINED_SCHEMA
    elif (digest == _ALL_TASK_SCOPE_SHA256 and tasks == _ALL_TASK_SCOPE_BYTES
          and hmac.compare_digest(_sha(tasks), _ALL_TASK_SCOPE_SHA256)):
        scope = _ALL_TASK_ROUTE_SCOPE
        descriptor_schema = "wd.bridge-mind-q4-memory-descriptor.v3"
        projection_schema = _ALL_TASK_COMBINED_SCHEMA
    else:
        raise ValueError("operator_task_list_mismatch")
    descriptor = _pinned(values["descriptor_bytes"], values["descriptor_sha256"])
    memory = _pinned(values["memory_bytes"], values["memory_sha256"], limit=1024 * 1024)
    encoder_binding = _pinned(values["encoder_binding_bytes"], values["encoder_binding_sha256"])
    index_binding = _pinned(values["index_binding_bytes"], values["index_binding_sha256"])
    if (type(descriptor) is not dict
            or set(descriptor) != {"schema", "scope", "memory_sha256", "dim", "encoder"}
            or descriptor["schema"] != descriptor_schema
            or descriptor["scope"] != scope
            or type(descriptor["dim"]) is not int or descriptor["dim"] != _Q4_DIM
            or descriptor["memory_sha256"] != values["memory_sha256"]):
        raise ValueError("invalid_descriptor")
    identity = _q4_identity(descriptor["encoder"])
    if (not _hex(values["encoder_sha256"])
            or not hmac.compare_digest(_sha(_canonical(identity)), values["encoder_sha256"])
            or type(values["runtime_revision"]) is not str
            or values["runtime_revision"] != identity["revision"]):
        raise ValueError("encoder_binding_mismatch")
    _q4_bindings(encoder_binding, index_binding, identity)
    if (type(memory) is not dict or memory.get("schema") != "wd.bridge-mind-hex-memory-step2.v1"
            or memory.get("scope") != descriptor["scope"]
            or type(memory.get("dim")) is not int or memory["dim"] != _Q4_DIM
            or memory.get("encoder") != identity or memory.get("projection_schema") != projection_schema
            or memory.get("projection_sha256") != values["projection_sha256"]
            or type(memory.get("cells")) is not dict or not memory["cells"]
            or not set(memory["cells"]) <= _Q4_CELLS
            or type(values["cell_snapshots"]) is not dict
            or set(values["cell_snapshots"]) != set(memory["cells"])):
        raise ValueError("invalid_memory")
    return descriptor, memory, encoder_binding, index_binding


def _q4_provider_identity(provider, expected, method):
    # Calling arbitrary in-process objects is an explicit caller trust boundary.
    # Matching this metadata cannot authenticate their implementation or globals.
    identity = getattr(provider, "identity", None)
    if (type(identity) is not dict or _canonical(identity) != _canonical(expected)
            or not callable(getattr(provider, method, None))):
        raise ValueError("invalid_provider")


def _q4_json_budget(raw, max_nodes):
    """Scan UTF-8 JSON/JSONL bytes in constant space; parsing stays authoritative.

    Every valid JSON container, key and scalar starts one counted token. Escaped
    quotes/backslashes keep punctuation inside strings inert; UTF-8 multibyte
    characters cannot contain an ASCII quote or backslash byte. This is only an
    allocation preflight, not a replacement JSON syntax/duplicate-key check.
    """
    import codecs
    # json.loads(bytes) also accepts UTF-16/32, whose code units can hide ASCII
    # punctuation from this UTF-8 scanner. Raw NUL is never valid JSON text.
    if b"\x00" in raw:
        raise ValueError("cell_json_encoding")
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        for start in range(0, len(raw), 65536):
            decoder.decode(raw[start:start + 65536], final=False)
        decoder.decode(b"", final=True)
    except UnicodeError:
        raise ValueError("cell_json_encoding") from None
    nodes = depth = 0
    quoted = escaped = atom = False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:  # backslash
                escaped = True
            elif byte == 34:  # quote
                quoted = False
            continue
        if byte in b" \t\r\n,:":
            atom = False
            continue
        if byte in (125, 93):  # object/array end
            depth -= 1
            atom = False
            continue
        if byte == 34:
            quoted, atom = True, False
            nodes += 1
        elif byte in (123, 91):  # object/array start
            depth += 1
            atom = False
            nodes += 1
            if depth > _Q4_V3_JSON_MAX_DEPTH:
                raise ValueError("cell_json_depth_budget")
        elif not atom:
            atom = True
            nodes += 1
        if nodes > max_nodes:
            raise ValueError("cell_json_node_budget")


def _q4_cell_controls(cell_id, item, bound, memory, records, *, complete_limits=None):
    complete = complete_limits is not None
    artifact_limit = (_Q4_BOUNDED_V3_ARTIFACT_BYTES
                      if memory["scope"] == _ALL_TASK_ROUTE_SCOPE else _Q4_ARTIFACT_BYTES)
    if complete:
        wanted = sum(1 for record in records.values() if _Q4_PLACEMENT.get(record["meta"]["type"]) == cell_id) * 2
        if (type(complete_limits) is not dict
                or set(complete_limits) != {"count", "meta", "provenance", "index", "vectors"}
                or any(type(value) is not int or value <= 0 for value in complete_limits.values())
                or complete_limits["count"] != wanted or wanted <= 0
                or complete_limits["vectors"] != wanted * _Q4_DIM * 4
                or complete_limits["index"] != complete_limits["vectors"] + 65536):
            raise ValueError("invalid_complete_limits")
        artifact_limit = max(complete_limits["meta"], complete_limits["provenance"])
    if (type(item) is not dict or set(item) != {"pointer", "log", "artifacts"}
            or type(bound) is not dict or type(bound.get("generation")) is not int
            or bound["generation"] < 0 or not _hex(bound.get("receipt_sha256"))
            or not set(bound) <= {"generation", "seq", "receipt_sha256", "count"}):
        raise ValueError("invalid_cell")
    pointer_bytes, log_bytes, data = item["pointer"], item["log"], item["artifacts"]
    if (type(pointer_bytes) is not bytes or not 0 < len(pointer_bytes) <= 65536
            or type(log_bytes) is not bytes or not 0 < len(log_bytes) <= _Q4_ARTIFACT_BYTES
            or type(data) is not dict
            or not {"receipt", "index", "meta", "provenance"} <= set(data)
            or not set(data) <= {"receipt", "index", "meta", "provenance", "vectors"}
            or any(type(raw) is not bytes for raw in data.values())):
        raise ValueError("invalid_cell_bytes")
    data = dict(data)  # Capture immutable bytes before any provider is invoked.
    pointer = json.loads(pointer_bytes, object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)
    if (type(pointer) is not dict or set(pointer) != {"generation", "seq", "receipt_sha256"}
            or type(pointer["generation"]) is not int or pointer["generation"] != bound["generation"]
            or type(pointer["seq"]) is not int or pointer["seq"] < 1
            or pointer["receipt_sha256"] != bound["receipt_sha256"]):
        raise ValueError("invalid_cell_pointer")
    if "seq" in bound and (type(bound["seq"]) is not int or bound["seq"] != pointer["seq"]):
        raise ValueError("cell_sequence_mismatch")
    lines = log_bytes.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    if not lines or len(lines) > 100000:
        raise ValueError("invalid_cell_log")
    previous = "0" * 64
    found = None
    for number, raw in enumerate(lines, 1):
        line = json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)
        if (type(line) is not dict or line.get("schema") != "wd.bridge-mind-hex-cell-log.v1"
                or type(line.get("seq")) is not int or line["seq"] != number
                or line.get("prev_line_sha256") != previous):
            raise ValueError("invalid_cell_log")
        previous = _sha(raw)
        if number == pointer["seq"]:
            found = line
    if (found is None or type(found.get("generation")) is not int
            or found["generation"] != pointer["generation"]
            or found.get("receipt_sha256") != pointer["receipt_sha256"]):
        raise ValueError("cell_log_binding_mismatch")
    receipt = _pinned(data["receipt"], bound["receipt_sha256"], limit=1024 * 1024)
    content = receipt.get("content") if type(receipt) is dict else None
    if (type(receipt) is not dict or receipt.get("schema") != "wd.bridge-mind-hex-cell.v1"
            or receipt.get("scope") != memory["scope"] or type(content) is not dict
            or receipt.get("content_sha256") != _sha(_canonical(content))
            or content.get("cell_id") != cell_id or type(content.get("count")) is not int
            or not 0 < content["count"] <= (complete_limits["count"] if complete else
                _Q4_BOUNDED_V3_MAX_ROWS if memory["scope"] == _ALL_TASK_ROUTE_SCOPE else _Q4_MAX_ROWS)
            or content["count"] % 2
            or type(content.get("dim")) is not int or content["dim"] != _Q4_DIM
            or content.get("encoder") != memory["encoder"]
            or content.get("projection_schema") != memory["projection_schema"]
            or content.get("projection_sha256") != memory["projection_sha256"]
            or not _hex(content.get("ids_sha256")) or not _hex(content.get("pairs_sha256"))
            or type(content.get("files")) is not dict):
        raise ValueError("invalid_cell_receipt")
    if "count" in bound and (type(bound["count"]) is not int or bound["count"] != content["count"]):
        raise ValueError("cell_count_mismatch")
    if content.get("cutoff_utc") != memory.get("cutoff_utc"):
        raise ValueError("cell_cutoff_mismatch")
    files = content["files"]
    if (not {"index", "meta", "provenance"} <= set(files)
            or not set(files) <= {"index", "meta", "provenance", "vectors"}
            or any(not _hex(pin) for pin in files.values())
            or len(data["index"]) > (complete_limits["index"] if complete else 256 * 1024 * 1024)):
        raise ValueError("invalid_cell_artifacts")
    for name in ("index", "meta", "provenance", "vectors"):
        if name in data:
            if name not in files or not hmac.compare_digest(_sha(data[name]), files[name]):
                raise ValueError("cell_artifact_mismatch")
            if name in ("meta", "provenance") and len(data[name]) > artifact_limit:
                raise ValueError("cell_artifact_over_budget")
    count = content["count"]
    if complete and (count != complete_limits["count"]
                     or len(data["meta"]) != complete_limits["meta"]
                     or len(data["provenance"]) != complete_limits["provenance"]
                     or "vectors" not in data or len(data["vectors"]) != complete_limits["vectors"]):
        raise ValueError("complete_cell_size_mismatch")
    if memory["scope"] == _ALL_TASK_ROUTE_SCOPE:
        # Valid JSONL has at most one CRLF (or CR/LF) separator per row.
        # Check before splitlines can allocate a list for millions of blanks.
        if data["provenance"].count(b"\n") + data["provenance"].count(b"\r") > 2 * count:
            raise ValueError("cell_json_line_budget")
        for name in ("meta", "provenance"):
            _q4_json_budget(data[name], 16 + _Q4_V3_JSON_NODES_PER_ROW * count)
    meta = _pinned(data["meta"], files["meta"], limit=artifact_limit)
    if (type(meta) is not dict or set(meta) != {"dim", "doc_ids", "texts", "metadata"}
            or type(meta["dim"]) is not int or meta["dim"] != _Q4_DIM
            or any(type(meta[name]) is not list or len(meta[name]) != count
                   for name in ("doc_ids", "texts", "metadata"))
            or any(type(value) is not str for value in meta["doc_ids"])
            or len(set(meta["doc_ids"])) != count
            or content["ids_sha256"] != _sha("\n".join(meta["doc_ids"]).encode())
            or any(type(value) is not dict for value in meta["metadata"])):
        raise ValueError("invalid_cell_meta")
    raw_rows = data["provenance"].splitlines()
    if len(raw_rows) != count:
        raise ValueError("invalid_cell_rows")
    rows, seen = [], set()
    cutoff = _utc(content.get("cutoff_utc"))
    for position, raw in enumerate(raw_rows):
        if memory["scope"] == _ALL_TASK_ROUTE_SCOPE:
            # Match the preflight's encoding; never let the parser auto-detect
            # a different encoding from these immutable bytes.
            raw = raw.decode("utf-8")
        row = json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)
        provenance = row.get("provenance") if type(row) is dict else None
        if (type(row) is not dict or type(provenance) is not dict or row.get("kind") != "event"
                or row.get("cell_id") != cell_id or row.get("record_id") != meta["doc_ids"][position]
                or _utc(row.get("time_utc")) >= cutoff):
            raise ValueError("invalid_cell_row")
        record_id, view = provenance.get("record"), provenance.get("view")
        record = records.get(record_id) if type(record_id) is str else None
        if (record is None or view not in ("w", "d") or (record_id, view) in seen
                or row["record_id"] != record_id + "#" + view
                or row["time_utc"] != record["time_utc"]
                or _Q4_PLACEMENT.get(record["meta"]["type"]) != cell_id
                or meta["texts"][position] != decode_text(record["stored_text"])
                or provenance != dict(record["provenance"], record=record_id, view=view,
                                      ref_kind="sha256_of_projected_metadata", canonical_event=False)):
            raise ValueError("cell_source_binding_mismatch")
        seen.add((record_id, view))
        rows.append((record_id, view))
    if any((record_id, other) not in seen for record_id, _ in seen for other in ("w", "d")):
        raise ValueError("cell_view_missing")
    if "vectors" in data and len(data["vectors"]) != count * _Q4_DIM * 4:
        raise ValueError("invalid_retained_vectors")
    return data, content, meta, rows


def _q4_complete_cell_controls(cell_id, item, bound, memory, records, limits):
    # Explicit wrapper prevents missing/false capacity from selecting legacy mode.
    if (type(limits) is not dict or set(limits) != {"count", "meta", "provenance", "index", "vectors"}
            or any(type(value) is not int or value <= 0 for value in limits.values())):
        raise ValueError("invalid_complete_limits")
    return _q4_cell_controls(cell_id, item, bound, memory, records, complete_limits=limits)


def _q4_complete_source_limits(records):
    """Derive exact cell metadata sizes from already re-derived source records."""
    cells = {}
    for record in records.values():
        cell_id = _Q4_PLACEMENT.get(record["meta"]["type"])
        if cell_id not in _Q4_CELLS:
            raise ValueError("invalid_complete_placement")
        cells.setdefault(cell_id, []).append(record)
    result = {}
    for cell_id, items in cells.items():
        ids, texts, provenance_size = [], [], 0
        for record in items:
            for view in ("w", "d"):
                doc_id = record["record_id"] + "#" + view
                ids.append(doc_id)
                texts.append(decode_text(record["stored_text"]))
                row = {"record_id": doc_id, "kind": "event", "time_utc": record["time_utc"],
                       "cell_id": cell_id, "provenance": dict(record["provenance"],
                           record=record["record_id"], view=view,
                           ref_kind="sha256_of_projected_metadata", canonical_event=False)}
                provenance_size += len(_canonical(row)) + 1
        meta = _canonical({"dim": _Q4_DIM, "doc_ids": ids, "texts": texts, "metadata": [{} for _ in ids]})
        count = len(ids)
        result[cell_id] = {"count": count, "meta": len(meta), "provenance": provenance_size,
                           "vectors": count * _Q4_DIM * 4, "index": count * _Q4_DIM * 4 + 65536}
    return result


def _q4_vector(raw):
    import math
    if len(raw) != _Q4_DIM:
        raise ValueError("invalid_vector_dimension")
    vector = []
    for value in raw:
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("invalid_vector")
        vector.append(float(value))
    norm = math.sqrt(sum(value * value for value in vector))
    if not math.isfinite(norm) or abs(norm - 1.0) > 0.001:
        raise ValueError("vector_not_normalized")
    return tuple(vector)


def _provider_cancellation(error):
    """Keep cancellation signals, not provider-supplied messages or contexts.

    For an exception group, inspect every leaf and propagate the cancellation
    signals as a new flat group in their original order. Other leaves and all
    original messages, causes, contexts and tracebacks are intentionally not
    returned. Exact exception subclass identity and group shape are not kept.
    """
    pending, signals = [error], []
    while pending:
        current = pending.pop()
        kind = type(current)
        if issubclass(kind, BaseExceptionGroup):
            # Access the built-in descriptor directly, bypassing any custom
            # exception subclass's attribute hooks.
            pending.extend(reversed(BaseExceptionGroup.exceptions.__get__(current)))
        elif issubclass(kind, KeyboardInterrupt):
            signals.append(KeyboardInterrupt())
        elif issubclass(kind, asyncio.CancelledError):
            signals.append(asyncio.CancelledError())
    if not signals:
        return None
    if issubclass(type(error), BaseExceptionGroup):
        return BaseExceptionGroup("provider_cancelled", signals)
    return signals[0]


def _provider_result(operation):
    # Leave our except block before denying or propagating a cancellation.
    # Python may still attach an exception already active in the caller as
    # __context__; `from None` suppresses that context from the traceback.
    succeeded, output, problem, stopped = False, None, None, False
    try:
        output = operation()
        succeeded = True
    except BaseException as exc:
        problem = exc
        stopped = _is_active_idle_cancel_error(exc)
    operation = None
    if not succeeded:
        if stopped:
            problem = None
            raise ValueError("owner_stopping") from None
        cancellation = _provider_cancellation(problem)
        problem = None
        if cancellation is not None:
            raise cancellation from None
        _deny()
    return output


def _provider_float32_scalar(value):
    import struct
    if type(value) in (int, float):
        return value
    if (getattr(getattr(value, "dtype", None), "str", None) != "<f4"
            or type(getattr(value, "shape", None)) is not tuple or value.shape != ()
            or not callable(getattr(value, "item", None))
            or not callable(getattr(value, "tobytes", None))):
        raise ValueError("invalid_float32_scalar")
    number, raw = value.item(), value.tobytes()
    if (type(number) not in (int, float) or type(raw) is not bytes or len(raw) != 4
            or struct.pack("<f", number) != raw):
        raise ValueError("invalid_float32_scalar_bits")
    return struct.unpack("<f", raw)[0]


def _provider_float32_array(value, shape):
    # Inspect bounded dimensions and dtype before asking a native object to copy.
    actual = getattr(value, "shape", None)
    if (getattr(getattr(value, "dtype", None), "str", None) != "<f4"
            or type(actual) is not tuple or len(actual) != len(shape)
            or any(type(n) is not int for n in actual)
            or actual != shape or not callable(getattr(value, "tolist", None))
            or not callable(getattr(value, "tobytes", None))):
        raise ValueError("invalid_float32_array")
    values, raw = value.tolist(), value.tobytes()
    size = 4
    for dimension in shape:
        size *= dimension
    if type(values) is not list or type(raw) is not bytes or len(raw) != size:
        raise ValueError("invalid_float32_array_bytes")
    return values, raw


def _provider_vector(value):
    import struct
    raw = None
    if type(value) not in (tuple, list):
        value, raw = _provider_float32_array(value, (_Q4_DIM,))
    if len(value) != _Q4_DIM:
        raise ValueError("invalid_vector_dimension")
    vector = _q4_vector(tuple(_provider_float32_scalar(number) for number in value))
    if raw is not None and struct.pack("<" + "f" * _Q4_DIM, *vector) != raw:
        raise ValueError("invalid_float32_array_bits")
    return _q4_vector(struct.unpack("<" + "f" * _Q4_DIM, raw)) if raw is not None else vector


def _provider_matrix(value, count):
    import struct
    raw = None
    if type(value) not in (tuple, list):
        value, raw = _provider_float32_array(value, (count, _Q4_DIM))
    if len(value) != count:
        raise ValueError("invalid_matrix_count")
    rows = tuple(_provider_vector(row) for row in value)
    if raw is not None:
        # Compare per row without constructing a second full matrix buffer.
        width = _Q4_DIM * 4
        converted = []
        for position, row in enumerate(rows):
            if struct.pack("<" + "f" * _Q4_DIM, *row) != raw[position * width:(position + 1) * width]:
                raise ValueError("invalid_float32_matrix_bits")
            converted.append(_q4_vector(struct.unpack(
                "<" + "f" * _Q4_DIM, raw[position * width:(position + 1) * width])))
        rows = tuple(converted)
    return rows


def _provider_index_controls(index, max_rows=None):
    if max_rows is None:
        max_rows = _Q4_MAX_ROWS
    dimension, count, metric = (getattr(index, name, None) for name in ("d", "ntotal", "metric_type"))
    if (type(dimension) is not int or dimension != _Q4_DIM
            or type(count) is not int or not 0 < count <= max_rows
            or type(metric) is not int or metric != 0
            or not callable(getattr(index, "reconstruct_n", None))):
        raise ValueError("invalid_decoded_index")
    return dimension, count, metric


class _ReadonlyEncoderAdapter:
    __slots__ = ("_encoder", "_identity_bytes")

    def __init__(self, encoder, binding):
        self._encoder, self._identity_bytes = encoder, _canonical(binding)

    @property
    def identity(self):
        return json.loads(self._identity_bytes)

    def _query(self, text):
        if type(text) is not str or not 0 < len(text) <= 4000:
            raise ValueError("invalid_query")
        # The trusted encoder owns the approved query prefix and normalization.
        # Passing raw text avoids adding the E5 prefix twice.
        return _provider_vector(self._encoder.query(text))

    def query(self, text):
        return _provider_result(lambda: self._query(text))


class _ReadonlyDecodedIndex:
    __slots__ = ("_index", "_controls", "_allow_bounded_v3")

    def __init__(self, index, allow_bounded_v3=False):
        self._allow_bounded_v3 = allow_bounded_v3
        maximum = _Q4_BOUNDED_V3_MAX_ROWS if allow_bounded_v3 else None
        self._controls = _provider_index_controls(index, maximum)
        self._index = index

    @property
    def d(self):
        return self._controls[0]

    @property
    def ntotal(self):
        return self._controls[1]

    @property
    def metric_type(self):
        return self._controls[2]

    def _reconstruct(self, start, count):
        maximum = _Q4_BOUNDED_V3_MAX_ROWS if self._allow_bounded_v3 else None
        if (type(start) is not int or type(count) is not int
                or start != 0 or count != self.ntotal or count > _Q4_MAX_ROWS
                or _provider_index_controls(self._index, maximum) != self._controls):
            raise ValueError("invalid_reconstruction_range")
        rows = _provider_matrix(self._index.reconstruct_n(start, count), count)
        if _provider_index_controls(self._index, maximum) != self._controls:
            raise ValueError("decoded_index_changed")
        return rows

    def reconstruct_n(self, start, count):
        return _provider_result(lambda: self._reconstruct(start, count))

    def _reconstruct_chunk(self, start, count):
        if (self._allow_bounded_v3 is not True or type(start) is not int or type(count) is not int
                or start < 0 or not 0 < count <= _Q4_BOUNDED_CHUNK_ROWS
                or start + count > self.ntotal
                or _provider_index_controls(self._index, _Q4_BOUNDED_V3_MAX_ROWS) != self._controls):
            raise ValueError("invalid_reconstruction_range")
        rows = _provider_matrix(self._index.reconstruct_n(start, count), count)
        if _provider_index_controls(self._index, _Q4_BOUNDED_V3_MAX_ROWS) != self._controls:
            raise ValueError("decoded_index_changed")
        return rows

    def reconstruct_chunk(self, start, count):
        return _provider_result(lambda: self._reconstruct_chunk(start, count))


class _ReadonlyIndexAdapter:
    __slots__ = ("_decoder", "_identity_bytes", "_index_sha256s", "_allow_bounded_v3")

    def __init__(self, decoder, binding, index_sha256s, allow_bounded_v3=False):
        self._decoder, self._identity_bytes = decoder, _canonical(binding)
        self._index_sha256s = frozenset(index_sha256s)
        self._allow_bounded_v3 = allow_bounded_v3

    @property
    def identity(self):
        return json.loads(self._identity_bytes)

    def _load(self, raw):
        if (type(raw) is not bytes or not 0 < len(raw) <= 256 * 1024 * 1024
                or _sha(raw) not in self._index_sha256s):
            raise ValueError("unverified_index_bytes")
        return _ReadonlyDecodedIndex(self._decoder(raw), self._allow_bounded_v3)

    def load(self, raw):
        return _provider_result(lambda: self._load(raw))


class _CompleteDecodedIndex:
    """Full-profile chunked decoder with an exact source-derived row count."""
    __slots__ = ("_index", "_controls", "_rows")

    def __init__(self, index, rows):
        if type(rows) is not int or rows <= 0:
            raise ValueError("invalid_complete_rows")
        self._rows = rows
        self._controls = _provider_index_controls(index, rows)
        if self._controls[1] != rows:
            raise ValueError("invalid_complete_rows")
        self._index = index

    @property
    def d(self): return self._controls[0]

    @property
    def ntotal(self): return self._controls[1]

    @property
    def metric_type(self): return self._controls[2]

    def reconstruct_n(self, start, count):
        if (type(start) is not int or type(count) is not int or start < 0
                or not 0 < count <= _Q4_BOUNDED_CHUNK_ROWS or start + count > self._rows
                or _provider_index_controls(self._index, self._rows) != self._controls):
            raise ValueError("invalid_complete_reconstruction")
        rows = _provider_matrix(self._index.reconstruct_n(start, count), count)
        if _provider_index_controls(self._index, self._rows) != self._controls:
            raise ValueError("decoded_index_changed")
        return rows


class _CompleteIndexAdapter:
    __slots__ = ("_decoder", "_by_hash")

    def __init__(self, decoder, source_limits):
        if (type(source_limits) is not dict or not source_limits
                or any(not _hex(key) or type(value) is not int or value <= 0
                       for key, value in source_limits.items())):
            raise ValueError("invalid_complete_index_limits")
        self._decoder, self._by_hash = decoder, dict(source_limits)

    def load(self, raw):
        if type(raw) is not bytes or not raw:
            raise ValueError("invalid_complete_index")
        rows = self._by_hash.get(_sha(raw))
        if rows is None or len(raw) > rows * _Q4_DIM * 4 + 65536:
            raise ValueError("invalid_complete_index")
        return _CompleteDecodedIndex(self._decoder(raw), rows)


class _CompleteQueryIndexProvider:
    __slots__ = ("_decoder", "_identity_bytes")

    def __init__(self, decoder, binding):
        self._decoder, self._identity_bytes = decoder, _canonical(binding)

    @property
    def identity(self):
        return json.loads(self._identity_bytes)

    def load(self, raw):
        return _provider_result(lambda: self._decoder(raw))


def adapt_complete_readonly_providers(*, encoder, index_decoder, encoder_binding_bytes, encoder_binding_sha256,
                                      index_binding_bytes, index_binding_sha256):
    """Format caller-trusted providers for the opt-in complete query only.

    Binding metadata does not authenticate provider code, assets or computation.
    The complete query derives each decoder budget from its verified source.
    """
    def adapt():
        encoder_binding = _pinned(encoder_binding_bytes, encoder_binding_sha256)
        index_binding = _pinned(index_binding_bytes, index_binding_sha256)
        _q4_bindings(encoder_binding, index_binding)
        if (isinstance(encoder, type) or not callable(getattr(encoder, "query", None))
                or isinstance(index_decoder, type) or not callable(index_decoder)):
            raise ValueError("invalid_provider_inputs")
        return _ReadonlyEncoderAdapter(encoder, encoder_binding), _CompleteQueryIndexProvider(index_decoder, index_binding)
    return _provider_result(adapt)


def _adapt_readonly_providers(encoder, index_decoder, encoder_binding_bytes, encoder_binding_sha256,
                             index_binding_bytes, index_binding_sha256, index_sha256s, allow_bounded_v3):
    encoder_binding = _pinned(encoder_binding_bytes, encoder_binding_sha256)
    index_binding = _pinned(index_binding_bytes, index_binding_sha256)
    _q4_bindings(encoder_binding, index_binding)
    if (isinstance(encoder, type) or not callable(getattr(encoder, "query", None))
            or isinstance(index_decoder, type) or not callable(index_decoder)
            or type(index_sha256s) not in (tuple, list, set, frozenset)
            or not 0 < len(index_sha256s) <= len(_Q4_CELLS)
            or any(not _hex(digest) for digest in index_sha256s)
            or type(allow_bounded_v3) is not bool):
        raise ValueError("invalid_provider_inputs")
    return (_ReadonlyEncoderAdapter(encoder, encoder_binding),
            _ReadonlyIndexAdapter(index_decoder, index_binding, index_sha256s, allow_bounded_v3))


def adapt_readonly_providers(*, encoder, index_decoder, encoder_binding_bytes, encoder_binding_sha256,
                            index_binding_bytes, index_binding_sha256, index_sha256s, allow_bounded_v3=False):
    """Adapt caller-trusted objects to the strict read-only semantic ABI.

    No encoder/index provider is constructed here. The supplied query object and
    byte-only decoder execute caller-trusted code; protocol, metadata and hashes
    prove consistency, never object/code authentication or execution isolation.
    Only little-endian float32 arrays/scalars with exact shape and byte roundtrip
    are converted. Builtin sequences retain the reader's finite/norm/size checks.
    No casting, normalization, native imports, model load or fallback is added.
    ``allow_bounded_v3=True`` enables the separate chunk ABI and its larger,
    hard-bounded index ceiling. Default and legacy full-reconstruction semantics
    do not change; native providers may still allocate independently.
    Use the existing query_content_snapshot boundary for source/provenance
    validation; these facades alone do not authorize any source or runtime use.
    """
    return _provider_result(lambda: _adapt_readonly_providers(
        encoder, index_decoder, encoder_binding_bytes, encoder_binding_sha256,
        index_binding_bytes, index_binding_sha256, index_sha256s, allow_bounded_v3))


def _q4_decode_cells(captured, provider, records):
    import struct
    entries = {}
    for cell_id, (data, content, meta, rows) in captured.items():
        index = provider.load(data["index"])
        if (type(getattr(index, "d", None)) is not int or index.d != _Q4_DIM
                or type(getattr(index, "ntotal", None)) is not int or index.ntotal != content["count"]
                or type(getattr(index, "metric_type", None)) is not int or index.metric_type != 0
                or not callable(getattr(index, "reconstruct_n", None))):
            raise ValueError("invalid_decoded_index")
        vectors = index.reconstruct_n(0, content["count"])
        if len(vectors) != content["count"]:
            raise ValueError("invalid_decoded_count")
        pairs = hashlib.sha256()
        for position, (record_id, view) in enumerate(rows):
            vector = _q4_vector(vectors[position])
            raw = struct.pack("<" + "f" * _Q4_DIM, *vector)
            pairs.update(meta["doc_ids"][position].encode() + b"\x00" + raw)
            if "vectors" in data and data["vectors"][position * _Q4_DIM * 4:(position + 1) * _Q4_DIM * 4] != raw:
                raise ValueError("retained_vector_mismatch")
            entry = entries.setdefault(record_id, {})
            if view in entry:
                raise ValueError("duplicate_memory_view")
            entry[view] = vector
        if not hmac.compare_digest(pairs.hexdigest(), content["pairs_sha256"]):
            raise ValueError("decoded_pairs_mismatch")
    if set(entries) != set(records) or any(set(entry) != {"w", "d"} for entry in entries.values()):
        raise ValueError("incomplete_memory")
    return entries


def _q4_decode_cells_bounded_v3(captured, provider, records):
    """Validate all index rows first and retain bounded exact Python-float bytes.

    Provider callbacks remain caller-trusted and can allocate independently.
    The stored float64 values preserve the previous dot-product inputs; float32
    bytes are still used for the independently pinned pair and retained-vector
    checks. No result is returned until all cells and pairs are verified.
    """
    import struct
    if len(records) * 2 * _Q4_DIM * 8 > _Q4_BOUNDED_VECTOR_BYTES:
        raise ValueError("decoded_vector_budget")
    entries = {}
    for cell_id, (data, content, meta, rows) in captured.items():
        index = provider.load(data["index"])
        controls = _provider_index_controls(index, _Q4_BOUNDED_V3_MAX_ROWS)
        if controls[1] != content["count"]:
            raise ValueError("invalid_decoded_index")
        reconstruct = getattr(index, "reconstruct_chunk", None)
        if not callable(reconstruct):
            reconstruct = index.reconstruct_n
        pairs = hashlib.sha256()
        for start in range(0, content["count"], _Q4_BOUNDED_CHUNK_ROWS):
            count = min(_Q4_BOUNDED_CHUNK_ROWS, content["count"] - start)
            if _provider_index_controls(index, _Q4_BOUNDED_V3_MAX_ROWS) != controls:
                raise ValueError("decoded_index_changed")
            vectors = reconstruct(start, count)
            if (type(vectors) not in (tuple, list) or len(vectors) != count
                    or _provider_index_controls(index, _Q4_BOUNDED_V3_MAX_ROWS) != controls):
                raise ValueError("invalid_decoded_count")
            for relative, raw_vector in enumerate(vectors):
                position = start + relative
                record_id, view = rows[position]
                vector = _q4_vector(raw_vector)
                raw32 = struct.pack("<" + "f" * _Q4_DIM, *vector)
                pairs.update(meta["doc_ids"][position].encode() + b"\x00" + raw32)
                if ("vectors" in data and
                        data["vectors"][position * _Q4_DIM * 4:(position + 1) * _Q4_DIM * 4] != raw32):
                    raise ValueError("retained_vector_mismatch")
                entry = entries.setdefault(record_id, {})
                if view in entry:
                    raise ValueError("duplicate_memory_view")
                entry[view] = struct.pack("<" + "d" * _Q4_DIM, *vector)
        if not hmac.compare_digest(pairs.hexdigest(), content["pairs_sha256"]):
            raise ValueError("decoded_pairs_mismatch")
    if set(entries) != set(records) or any(set(entry) != {"w", "d"} for entry in entries.values()):
        raise ValueError("incomplete_memory")
    return entries


def _q4_decode_cells_complete_v1(captured, provider, records, *, retain=False):
    """Verify every source-derived pair without retaining a second vector copy.

    Counts and limits must already have been derived from the verified source
    and checked by _q4_complete_cell_controls. Allocation is still in memory;
    this does not guarantee RAM availability or prevent process-level OOM.
    Retained ranking inputs are canonicalized from the verified float32 bytes;
    the legacy bounded profile retains its original Python-float semantics.
    """
    import struct
    if type(retain) is not bool:
        raise ValueError("invalid_complete_retention")
    seen = {record_id: 0 for record_id in records}
    entries = {} if retain else None
    for cell_id, (data, content, meta, rows) in captured.items():
        count = content["count"]
        index = provider.load(data["index"])
        controls = _provider_index_controls(index, count)
        if controls[1] != count or len(rows) != count:
            raise ValueError("invalid_decoded_index")
        pairs = hashlib.sha256()
        for start in range(0, count, _Q4_BOUNDED_CHUNK_ROWS):
            length = min(_Q4_BOUNDED_CHUNK_ROWS, count - start)
            if _provider_index_controls(index, count) != controls:
                raise ValueError("decoded_index_changed")
            vectors = index.reconstruct_n(start, length)
            if (type(vectors) not in (tuple, list) or len(vectors) != length
                    or _provider_index_controls(index, count) != controls):
                raise ValueError("invalid_decoded_count")
            for relative, value in enumerate(vectors):
                position = start + relative
                record_id, view = rows[position]
                if record_id not in seen or view not in ("w", "d"):
                    raise ValueError("invalid_memory_view")
                flag = 1 if view == "w" else 2
                if seen[record_id] & flag:
                    raise ValueError("duplicate_memory_view")
                seen[record_id] |= flag
                raw = struct.pack("<" + "f" * _Q4_DIM, *_q4_vector(value))
                pairs.update(meta["doc_ids"][position].encode() + b"\x00" + raw)
                if data["vectors"][position * _Q4_DIM * 4:(position + 1) * _Q4_DIM * 4] != raw:
                    raise ValueError("retained_vector_mismatch")
                if retain:
                    canonical = struct.unpack("<" + "f" * _Q4_DIM, raw)
                    entries.setdefault(record_id, {})[view] = struct.pack("<" + "d" * _Q4_DIM, *canonical)
        if not hmac.compare_digest(pairs.hexdigest(), content["pairs_sha256"]):
            raise ValueError("decoded_pairs_mismatch")
    if any(mask != 3 for mask in seen.values()):
        raise ValueError("incomplete_memory")
    return entries


def _q4_self_match(query, text):
    words = _Q4_WORD.findall(query.lower())
    content = _Q4_WORD.findall(text.lower())
    if not words:
        return False
    if len(words) < 8:
        return (" " + " ".join(words) + " ") in (" " + " ".join(content) + " ")
    wanted = {" ".join(words[i:i + 8]) for i in range(len(words) - 7)}
    stored = {" ".join(content[i:i + 8]) for i in range(len(content) - 7)}
    return len(wanted & stored) >= 0.5 * len(wanted)


def _q4_rank(records, entries, encoder, query, when):
    import math
    import struct
    from collections import Counter
    ordered = sorted(records)
    texts = {key: decode_text(records[key]["stored_text"]) for key in ordered}
    limit = when - dt.timedelta(seconds=1)
    eligible = []
    for key in ordered:
        provenance = records[key]["provenance"]
        if _utc(provenance["available_utc"]) >= limit or _q4_self_match(query, texts[key]):
            continue
        if "valid_until_utc" in provenance and when >= _utc(provenance["valid_until_utc"]):
            continue
        eligible.append(key)
    if len(eligible) <= 3:
        return []
    vector = _q4_vector(encoder.query(query))
    def decoded(entry):
        if type(entry) is bytes:
            if len(entry) != _Q4_DIM * 8:
                raise ValueError("invalid_decoded_vector_bytes")
            return struct.unpack("<" + "d" * _Q4_DIM, entry)
        return entry

    scores = {view: {key: sum(a * b for a, b in zip(decoded(entries[key][view]), vector))
                     for key in eligible} for view in ("w", "d")}
    tokens = {key: Counter(_Q4_TOKEN.findall(texts[key].lower())) for key in ordered}
    lengths = {key: sum(tokens[key].values()) for key in ordered}
    average = sum(lengths.values()) / len(ordered)
    lexical = {key: 0.0 for key in eligible}
    for token in sorted(set(_Q4_TOKEN.findall(query.lower()))):
        frequency = sum(token in tokens[key] for key in ordered)
        if not frequency:
            continue
        idf = math.log(1.0 + (len(ordered) - frequency + 0.5) / (frequency + 0.5))
        for key in eligible:
            count = tokens[key][token]
            if count:
                norm = count + 1.2 * (1.0 - 0.75 + 0.75 * lengths[key] / average)
                lexical[key] += idf * count * 2.2 / norm
    scores["b"] = lexical
    ranks = {}
    for view, values in scores.items():
        ranks[view] = {key: number for number, key in enumerate(
            sorted(eligible, key=lambda key: (-values[key], key)), 1)}
        if view == "b":
            for key in eligible:
                if values[key] <= 0.0:
                    ranks[view][key] = max(len(eligible), 3) + 1
    agreed = [key for key in eligible if all(ranks[view][key] <= 3 for view in ("w", "d", "b"))]
    return sorted(agreed, key=lambda key: (
        -sum(1.0 / (60 + ranks[view][key]) for view in ("w", "d", "b")), key))[:3]


def _q4_complete_semantic_candidates(records, entries, encoder, query, when):
    """Suggest source-bound candidates, not verified semantic relevance.

    The two vector views are not claimed to be independent. The minimum
    cosine is a conservative initial operating choice, not a calibrated
    relevance guarantee. Original temporal and self-match gates still apply.
    """
    import math
    import struct
    from collections import Counter
    ordered = sorted(records)
    texts = {key: decode_text(records[key]["stored_text"]) for key in ordered}
    limit = when - dt.timedelta(seconds=1)
    eligible = []
    for key in ordered:
        provenance = records[key]["provenance"]
        if _utc(provenance["available_utc"]) >= limit or _q4_self_match(query, texts[key]):
            continue
        if "valid_until_utc" in provenance and when >= _utc(provenance["valid_until_utc"]):
            continue
        eligible.append(key)
    if len(eligible) <= 3:
        return []
    vector = _q4_vector(encoder.query(query))
    def decoded(value):
        if type(value) is bytes:
            if len(value) != _Q4_DIM * 8:
                raise ValueError("invalid_decoded_vector_bytes")
            return struct.unpack("<" + "d" * _Q4_DIM, value)
        return value
    scores = {view: {key: sum(a * b for a, b in zip(decoded(entries[key][view]), vector))
                     for key in eligible} for view in ("w", "d")}
    ranks = {view: {key: number for number, key in enumerate(
        sorted(eligible, key=lambda key: (-scores[view][key], key)), 1)} for view in ("w", "d")}
    tokens = {key: Counter(_Q4_TOKEN.findall(texts[key].lower())) for key in ordered}
    lengths = {key: sum(tokens[key].values()) for key in ordered}
    average = sum(lengths.values()) / len(ordered)
    lexical = {key: 0.0 for key in eligible}
    for token in sorted(set(_Q4_TOKEN.findall(query.lower()))):
        frequency = sum(token in tokens[key] for key in ordered)
        if not frequency:
            continue
        idf = math.log(1.0 + (len(ordered) - frequency + 0.5) / (frequency + 0.5))
        for key in eligible:
            count = tokens[key][token]
            if count:
                norm = count + 1.2 * (1.0 - 0.75 + 0.75 * lengths[key] / average)
                lexical[key] += idf * count * 2.2 / norm
    lexical_rank = {key: number for number, key in enumerate(
        sorted(eligible, key=lambda key: (-lexical[key], key)), 1)}
    candidates = [key for key in eligible if all(
        ranks[view][key] <= 3 and scores[view][key] >= 0.55 for view in ("w", "d"))]
    return sorted(candidates, key=lambda key: (
        -(sum(1.0 / (60 + ranks[view][key]) for view in ("w", "d"))
          + (1.0 / (60 + lexical_rank[key]) if lexical[key] > 0.0 else 0.0)), key))[:3]


def _query_content_snapshot(values):
    descriptor, memory, encoder_binding, index_binding = _q4_controls(values)
    snapshot = {key: values[key] for key in _Q4_SOURCE_KEYS}
    projection, context, initial_report = _verified(snapshot)
    record_list = projection["messages"]["records"]
    records = {record["record_id"]: record for record in record_list}
    bounded_v3 = descriptor["scope"] == _ALL_TASK_ROUTE_SCOPE and len(records) * 2 > _Q4_MAX_ROWS
    maximum_rows = _Q4_BOUNDED_V3_MAX_ROWS if bounded_v3 else _Q4_MAX_ROWS
    if (not records or len(records) != len(record_list) or len(records) * 2 > maximum_rows
            or (bounded_v3 and len(records) * 2 * _Q4_DIM * 8 > _Q4_BOUNDED_VECTOR_BYTES)):
        raise ValueError("invalid_memory_record_count")
    if (type(memory.get("records")) is not int or memory["records"] != len(records)
            or memory.get("views") != ["w", "d"] or memory.get("independent_views") is not False
            or memory.get("cutoff_utc") != max(record["available_utc"] for record in record_list)):
        raise ValueError("memory_record_binding_mismatch")
    captured, total = {}, len(values["memory_bytes"]) + len(values["projection_bytes"])
    if descriptor["scope"] == _ALL_TASK_ROUTE_SCOPE:
        # Check aggregate bytes and pinned receipt row counts before expanding
        # any cell metadata. The full cell checks below are still mandatory.
        declared_rows = 0
        for cell_id, item in values["cell_snapshots"].items():
            if (type(item) is not dict or type(item.get("pointer")) is not bytes
                    or type(item.get("log")) is not bytes or type(item.get("artifacts")) is not dict
                    or any(type(raw) is not bytes for raw in item["artifacts"].values())):
                raise ValueError("invalid_cell_bytes")
            total += len(item["pointer"]) + len(item["log"]) + sum(map(len, item["artifacts"].values()))
            if total > _Q4_TOTAL_BYTES:
                raise ValueError("memory_over_budget")
            bound = memory["cells"][cell_id]
            if type(bound) is not dict or not _hex(bound.get("receipt_sha256")):
                raise ValueError("invalid_cell")
            receipt = _pinned(item["artifacts"]["receipt"], bound["receipt_sha256"], limit=1024 * 1024)
            content = receipt.get("content") if type(receipt) is dict else None
            count = content.get("count") if type(content) is dict else None
            if type(count) is not int or not 0 < count <= _Q4_BOUNDED_V3_MAX_ROWS or count % 2:
                raise ValueError("invalid_cell_receipt")
            declared_rows += count
            if declared_rows > len(records) * 2:
                raise ValueError("memory_row_budget")
        if declared_rows != len(records) * 2:
            raise ValueError("incomplete_memory")
        total = len(values["memory_bytes"]) + len(values["projection_bytes"])
    for cell_id in sorted(memory["cells"]):
        item = values["cell_snapshots"][cell_id]
        # All cells' bounded controls, bytes, hashes and source metadata are
        # checked before the separate decoder loop or any query input read.
        data, content, meta, rows = _q4_cell_controls(cell_id, item, memory["cells"][cell_id], memory, records)
        total += len(item["pointer"]) + len(item["log"]) + sum(map(len, data.values()))
        if total > _Q4_TOTAL_BYTES:
            raise ValueError("memory_over_budget")
        captured[cell_id] = data, content, meta, rows
    pairs = [pair for _, _, _, rows in captured.values() for pair in rows]
    expected_pairs = {(key, view) for key in records for view in ("w", "d")}
    if len(pairs) != len(expected_pairs) or set(pairs) != expected_pairs:
        raise ValueError("incomplete_memory")
    encoder, index_provider = values["encoder_provider"], values["index_provider"]
    _q4_provider_identity(encoder, encoder_binding, "query")
    _q4_provider_identity(index_provider, index_binding, "load")
    entries = (_q4_decode_cells_bounded_v3(captured, index_provider, records) if bounded_v3
               else _q4_decode_cells(captured, index_provider, records))
    raw = values["stream"].read(65537)
    if type(raw) is not bytes or not 0 < len(raw) <= 65536:
        raise ValueError("invalid_query_bytes")
    query = json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)
    if (type(query) is not dict or set(query) != {"situation", "time"}
            or type(query["situation"]) is not str or not query["situation"].strip()
            or len(query["situation"]) > 4000):
        raise ValueError("invalid_query")
    when = _utc(query["time"])
    selected = _q4_rank(records, entries, encoder, query["situation"], when)
    hits = [{"ref_sha256": _sha(records[key]["provenance"]["event_ref"].encode()),
             "doc_id_sha256": _sha(key.encode()), "ref_kind": "sha256_of_projected_metadata",
             "canonical_event": False} for key in selected]
    resolved = resolve_content_results(hits, query["time"], **snapshot)
    _, _, final_report = _verified(snapshot)
    if initial_report != final_report:
        raise ValueError("source_changed")
    _q4_provider_identity(encoder, encoder_binding, "query")
    _q4_provider_identity(index_provider, index_binding, "load")
    all_tasks = descriptor["scope"] == _ALL_TASK_ROUTE_SCOPE
    output = {"schema": "wd.q4-content-snapshot-query.v3" if all_tasks else "wd.q4-content-snapshot-query.v2",
        "status": "ANSWER" if resolved else "ABSTAIN",
        "rule": "q4-rule-v1.2", "results": resolved, "binding": {
            "descriptor_sha256": values["descriptor_sha256"], "memory_sha256": values["memory_sha256"],
            "projection_sha256": values["projection_sha256"], "encoder_sha256": values["encoder_sha256"],
            "encoder_binding_sha256": values["encoder_binding_sha256"],
            "index_binding_sha256": values["index_binding_sha256"], "policy_sha256": values["policy_sha256"],
            "roster_sha256": values["roster_sha256"], "decision_sha256": values["decision_sha256"],
            ("task_scope_sha256" if all_tasks else "approved_tasks_sha256"): values["approved_tasks_sha256"]},
        "authority": "none", "publisher_authentication": "UNKNOWN", "provider_authentication": "UNKNOWN",
        "source_filter_attestation": "UNKNOWN", "freshness": "UNKNOWN", "same_user_aba": "UNKNOWN"}
    if len(_canonical(output)) > 1024 * 1024:
        raise ValueError("query_output_over_budget")
    return output


class _CompleteCheckedQueryIndex:
    __slots__ = ("_index", "_checkpoint")

    def __init__(self, index, checkpoint):
        self._index, self._checkpoint = index, checkpoint

    @property
    def d(self): return self._index.d

    @property
    def ntotal(self): return self._index.ntotal

    @property
    def metric_type(self): return self._index.metric_type

    def reconstruct_n(self, start, count):
        rows = self._index.reconstruct_n(start, count)
        self._checkpoint()
        return rows


class _CompleteCheckedQueryEncoder:
    __slots__ = ("_encoder", "_checkpoint", "_text", "_vector")

    def __init__(self, encoder, checkpoint):
        self._encoder, self._checkpoint = encoder, checkpoint
        self._text = self._vector = None

    def query(self, text):
        if self._vector is None:
            vector = _q4_vector(self._encoder.query(text))
            self._text, self._vector = text, vector
        elif text != self._text:
            raise ValueError("query_changed")
        self._checkpoint()
        return self._vector


def _q4_freeze_complete_cells(cells):
    """Capture only immutable cell bytes and exact built-in container shapes."""
    if type(cells) is not dict or any(type(key) is not str for key in cells):
        raise ValueError("invalid_cell_snapshot")
    frozen = {}
    for cell_id, item in cells.items():
        if (type(item) is not dict or set(item) != {"pointer", "log", "artifacts"}
                or type(item["pointer"]) is not bytes or type(item["log"]) is not bytes
                or type(item["artifacts"]) is not dict
                or any(type(name) is not str or type(raw) is not bytes
                       for name, raw in item["artifacts"].items())):
            raise ValueError("invalid_cell_snapshot")
        frozen[cell_id] = {"pointer": item["pointer"], "log": item["log"],
                           "artifacts": dict(item["artifacts"])}
    return frozen


def _query_complete_content_snapshot(values, *, _narrow=None):
    descriptor, memory, encoder_binding, index_binding = _q4_controls(values)
    if descriptor["scope"] != _ALL_TASK_ROUTE_SCOPE:
        raise ValueError("complete_scope_required")
    snapshot = {key: values[key] for key in _Q4_SOURCE_KEYS}
    if type(snapshot.get("messages")) is not dict:
        raise ValueError("invalid_snapshot")
    snapshot["messages"] = dict(snapshot["messages"])
    verifier = _verified_complete if _narrow is None else _narrow.verify_snapshot
    projection, _, initial_report = verifier(snapshot)
    # Capture independent immutable values, including the validated cursor's
    # fields, before any caller-provided provider or stream callback runs.
    cursor = snapshot["messages"]["end_cursor"]
    snapshot["messages"]["end_cursor"] = type(cursor)(cursor.offset, cursor.file_identity, cursor.generation)
    frozen_cells = _q4_freeze_complete_cells(values["cell_snapshots"])
    callback_keys = {"encoder_provider", "index_provider", "stream"}
    scalar_keys = _Q4_KEYS - _Q4_SOURCE_KEYS - callback_keys - {"cell_snapshots"}
    frozen_scalars = {key: values[key] for key in scalar_keys}
    callbacks = {key: values[key] for key in callback_keys}
    record_list = projection["messages"]["records"]
    records = {record["record_id"]: record for record in record_list}
    if (not records or len(records) != len(record_list) or type(memory.get("records")) is not int
            or memory["records"] != len(records) or memory.get("views") != ["w", "d"]
            or memory.get("independent_views") is not False
            or memory.get("cutoff_utc") != max(record["available_utc"] for record in record_list)):
        raise ValueError("memory_record_binding_mismatch")
    limits = _q4_complete_source_limits(records)
    if set(limits) != set(memory["cells"]):
        raise ValueError("incomplete_memory")
    captured, index_limits = {}, {}
    for cell_id in sorted(memory["cells"]):
        item = frozen_cells[cell_id]
        captured[cell_id] = _q4_complete_cell_controls(
            cell_id, item, memory["cells"][cell_id], memory, records, limits[cell_id])
        digest = _sha(captured[cell_id][0]["index"])
        count = limits[cell_id]["count"]
        if digest in index_limits and index_limits[digest] != count:
            raise ValueError("conflicting_index_counts")
        index_limits[digest] = count
    encoder, index_provider = values["encoder_provider"], values["index_provider"]
    _q4_provider_identity(encoder, encoder_binding, "query")
    _q4_provider_identity(index_provider, index_binding, "load")

    def checkpoint():
        if (type(values) is not dict or set(values) != _Q4_KEYS
                or any(type(values[key]) is not type(snapshot[key]) or values[key] != snapshot[key]
                       for key in _Q4_SOURCE_KEYS)
                or any(type(values[key]) is not type(frozen_scalars[key]) or values[key] != frozen_scalars[key]
                       for key in scalar_keys)
                or any(values[key] is not callbacks[key] for key in callback_keys)
                or _q4_freeze_complete_cells(values["cell_snapshots"]) != frozen_cells):
            raise ValueError("snapshot_changed")
        _, _, current = (verifier(snapshot) if _narrow is None else
                         _narrow.verify_snapshot(snapshot, _return_projection=False))
        if current != initial_report:
            raise ValueError("source_changed")
        if _narrow is not None:
            _narrow.recheck_selection(snapshot)

    checkpoint()
    def load(raw):
        index = index_provider.load(raw)
        checkpoint()
        return _CompleteCheckedQueryIndex(index, checkpoint)

    provider = _CompleteIndexAdapter(load, index_limits)
    entries = _q4_decode_cells_complete_v1(captured, provider, records, retain=True)
    raw = values["stream"].read(65537)
    checkpoint()
    if type(raw) is not bytes or not 0 < len(raw) <= 65536:
        raise ValueError("invalid_query_bytes")
    query = json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)
    if (type(query) is not dict or set(query) != {"situation", "time"}
            or type(query["situation"]) is not str or not query["situation"].strip()
            or len(query["situation"]) > 4000):
        raise ValueError("invalid_query")
    when = _utc(query["time"])
    checked_encoder = _CompleteCheckedQueryEncoder(encoder, checkpoint)
    selected = _q4_rank(records, entries, checked_encoder, query["situation"], when)
    candidate = not selected
    if candidate:
        selected = _q4_complete_semantic_candidates(records, entries, checked_encoder, query["situation"], when)
    hits = [{"ref_sha256": _sha(records[key]["provenance"]["event_ref"].encode()),
             "doc_id_sha256": _sha(key.encode()), "ref_kind": "sha256_of_projected_metadata",
             "canonical_event": False} for key in selected]
    resolved = (resolve_content_results(hits, query["time"], _complete=True, **snapshot)
                if _narrow is None else _narrow.resolve(hits, query["time"], snapshot))
    checkpoint()
    _q4_provider_identity(encoder, encoder_binding, "query")
    _q4_provider_identity(index_provider, index_binding, "load")
    checkpoint()
    output = {"schema": "wd.q4-content-snapshot-query.v3", "status": "ANSWER" if resolved else "ABSTAIN",
        "rule": "q4-rule-v1.2", "results": resolved, "binding": {
            "descriptor_sha256": values["descriptor_sha256"], "memory_sha256": values["memory_sha256"],
            "projection_sha256": values["projection_sha256"], "encoder_sha256": values["encoder_sha256"],
            "encoder_binding_sha256": values["encoder_binding_sha256"],
            "index_binding_sha256": values["index_binding_sha256"], "policy_sha256": values["policy_sha256"],
            "roster_sha256": values["roster_sha256"], "decision_sha256": values["decision_sha256"],
            "task_scope_sha256": values["approved_tasks_sha256"]}, "authority": "none",
        "publisher_authentication": "UNKNOWN", "provider_authentication": "UNKNOWN",
        "source_filter_attestation": "UNKNOWN", "freshness": "UNKNOWN", "same_user_aba": "UNKNOWN"}
    if candidate and resolved:
        output["status"] = "SEMANTIC_CANDIDATE"
        output["rule"] = "q4-complete-semantic-candidate-v1"
        output["relevance"] = "UNVERIFIED"
    if len(_canonical(output)) > 1024 * 1024:
        raise ValueError("query_output_over_budget")
    checkpoint()
    return output


_NARROW_MANIFEST_NAME = 'wd-mind-narrow-source-manifest.json'
_NARROW_SCHEMA = 'wd.mind-narrow-source-manifest.v1'


def _narrow_dependencies():
    bridge = _pinned_dependency('waggledance.core.bridge_log_reader', 'waggledance/core/bridge_log_reader.py',
                                ('_open_log', '_file_identity', '_parse_rows', '_read_generation'))
    absent = _pinned_dependency('tools.wd_mind_absent_generation_prefix_readonly',
                               'tools/wd_mind_absent_generation_prefix_readonly.py',
                               ('_plain', '_sidecar_absent', '_read_pinned'))
    return bridge, absent


def _is_history(cursor):
    token = getattr(cursor, 'generation', None)
    return isinstance(token, str) and token.startswith('wd-history-')


def _is_chain_history(cursor):
    token = getattr(cursor, 'generation', None)
    return isinstance(token, str) and token.startswith('wd-history-chain-v1-')


def _chain_dependency():
    _narrow_dependencies()
    segment_chain = _pinned_dependency(
        'tools.bridge_segment_chain',
        _CHAIN_SEGMENT_CODE,
        ('parse_manifest', 'locate_pin', 'read_verified_segment'),
    )
    chain_source = _pinned_dependency(
        'tools.bridge_chain_source',
        _CHAIN_SOURCE_CODE,
        ('make_chain_generation_token', 'parse_chain_generation_token',
         'check_chain_source', 'scan_chain_source'),
    )
    open_fn = chain_source.__dict__.get('open_chain_source')
    if (getattr(chain_source, 'chain', None) is not segment_chain
            or not callable(open_fn)
            or getattr(open_fn, '__module__', None) != 'tools.bridge_chain_source'):
        raise ValueError('dependency_origin_mismatch')
    return chain_source


def _chain_split_args(context):
    chain_source = _chain_dependency()
    source = context['messages']
    source_path = Path(source['source_path'])
    sidecar_path = Path(source['generation_path'])
    if sidecar_path != source_path.with_name('events.generation.json'):
        raise ValueError('chain_sidecar_path')
    cursor = source['end_cursor']
    sealed_bytes, pinned_chain_digest = chain_source.parse_chain_generation_token(
        cursor.generation
    )
    expected_sha = context['decision']['source_prefix']['sha256']
    return chain_source, source_path, cursor, sealed_bytes, pinned_chain_digest, expected_sha


def _history_binding(context):
    _, absent = _narrow_dependencies()
    source = context['messages']
    source_path = Path(source['source_path'])
    absent._sidecar_absent(source_path.with_name('events.chain.json'))
    absent._sidecar_absent(source_path.with_name('events.seal-intent.json'))
    history = _pinned_dependency('tools.wd_mind_history_prefix_readonly', _HISTORY_CODE,
                                 ('open_history', 'check_history'))
    return history, (source['source_path'], source['generation_path'], source['end_cursor'],
                     context['decision']['source_prefix']['sha256'])


class _CancellableSplitStream:
    """Thin split-stream wrapper polling active thread-scoped idle cancellation."""

    __slots__ = ("_stream",)

    def __init__(self, stream):
        self._stream = stream

    def tell(self):
        if _active_idle_cancel() is not None:
            _check_idle_cancelled()
        return self._stream.tell()

    def seek(self, offset):
        if _active_idle_cancel() is not None:
            _check_idle_cancelled()
        return self._stream.seek(offset)

    def read(self, *args):
        if _active_idle_cancel() is None:
            return self._stream.read(*args)
        _check_idle_cancelled()
        if not args or (len(args) == 1 and type(args[0]) is int and args[0] == -1):
            parts = []
            while True:
                _check_idle_cancelled()
                part = self._stream.read(_IDLE_CANCEL_READ_BYTES)
                _check_idle_cancelled()
                if not part:
                    break
                parts.append(part)
            return b"".join(parts)
        if len(args) == 1 and type(args[0]) is int and args[0] > _IDLE_CANCEL_READ_BYTES:
            remaining = args[0]
            parts = []
            while remaining > 0:
                _check_idle_cancelled()
                part = self._stream.read(min(_IDLE_CANCEL_READ_BYTES, remaining))
                _check_idle_cancelled()
                if not part:
                    break
                parts.append(part)
                remaining -= len(part)
            return parts[0] if len(parts) == 1 else b"".join(parts)
        data = self._stream.read(*args)
        _check_idle_cancelled()
        return data

    def readline(self, *args):
        if _active_idle_cancel() is None:
            return self._stream.readline(*args)
        _check_idle_cancelled()
        data = self._stream.readline(*args)
        _check_idle_cancelled()
        return data


@contextmanager
def _wrap_split_context(inner):
    _check_idle_cancelled()
    with inner as stream:
        _check_idle_cancelled()
        yield _CancellableSplitStream(stream)
        _check_idle_cancelled()
    _check_idle_cancelled()


def _open_split(context, budget=None):
    _check_idle_cancelled()
    cursor = context['messages']['end_cursor']
    if _is_chain_history(cursor):
        chain_source, source_path, cursor, _, _, expected_sha = _chain_split_args(context)
        inner = chain_source.open_chain_source(
            source_path,
            end_cursor=cursor,
            expected_prefix_sha256=expected_sha,
            legacy_generation_token=None,
            source_budget=budget,
            allow_rotation_extension=False,
        )
        return _wrap_split_context(inner)
    history, args = _history_binding(context)
    return _wrap_split_context(history.open_history(*args, source_budget=budget))


def _check_narrow_source(context):
    _check_idle_cancelled()
    messages = context['messages']
    cursor = messages['end_cursor']
    if _is_history(cursor):
        if _is_chain_history(cursor):
            chain_source, source_path, cursor, sealed_bytes, pinned_chain_digest, _ = (
                _chain_split_args(context)
            )
            info = chain_source.check_chain_source(
                source_path,
                pinned_chain_digest=pinned_chain_digest,
                expected_active_file_identity=cursor.file_identity,
                legacy_generation_token=None,
                end_offset=cursor.offset,
                allow_rotation_extension=False,
            )
            if (info['sealed_bytes'] != sealed_bytes
                    or info['pin_index'] != len(info['manifest']['entries']) - 1):
                raise ValueError('chain_rotation_not_allowed')
            _check_idle_cancelled()
            return
        history, args = _history_binding(context)
        history.check_history(*args)
        _check_idle_cancelled()
        return
    bridge, absent = _narrow_dependencies()
    source, sidecar = Path(messages['source_path']), Path(messages['generation_path'])
    with bridge._open_log(source) as stream:
        _narrow_fence(stream, source, sidecar, cursor, bridge, absent)
    _check_idle_cancelled()


@contextmanager
def _narrow_stream(context, bridge, absent, budget):
    _check_idle_cancelled()
    messages = context['messages']
    cursor = messages['end_cursor']
    if _is_history(cursor):
        with _open_split(context, budget) as stream:
            yield stream, None  # The split stream charges both files and both verification passes.
        return
    source, sidecar = Path(messages['source_path']), Path(messages['generation_path'])
    with bridge._open_log(source) as stream:
        _narrow_fence(stream, source, sidecar, cursor, bridge, absent)
        _check_idle_cancelled()
        yield stream, budget
        _check_idle_cancelled()
        _narrow_fence(stream, source, sidecar, cursor, bridge, absent)


def _narrow_fence(stream, source, sidecar, cursor, bridge, absent):
    """Fence the frozen prefix's identity, minimum length and generation."""
    if _is_history(cursor):
        raise ValueError('history_requires_both_parts')
    absent._plain(source, directory=False)
    absent._sidecar_absent(source.with_name('events.chain.json'))
    absent._sidecar_absent(source.with_name('events.seal-intent.json'))
    if cursor.generation is None:
        if sidecar != source.with_name('events.generation.json'):
            raise ValueError('sidecar_path')
        absent._sidecar_absent(sidecar)
    else:
        absent._plain(sidecar, directory=False)
        if bridge._read_generation(sidecar) != cursor.generation:
            raise ValueError('generation_changed')
    if bridge._file_identity(stream) != cursor.file_identity or os.fstat(stream.fileno()).st_size < cursor.offset:
        raise ValueError('source_changed')
    with bridge._open_log(source) as current:
        if bridge._file_identity(current) != cursor.file_identity or os.fstat(current.fileno()).st_size < cursor.offset:
            raise ValueError('source_replaced')
    absent._sidecar_absent(source.with_name('events.chain.json'))
    absent._sidecar_absent(source.with_name('events.seal-intent.json'))
    if cursor.generation is None:
        absent._sidecar_absent(sidecar)
    elif bridge._read_generation(sidecar) != cursor.generation:
        raise ValueError('generation_changed')


_NARROW_MAX_ROW_BYTES = 4 * 1024 * 1024
_NARROW_HISTORY_BLOCK_BYTES = 1024 * 1024


def _narrow_history_lines(stream, absent, budget, total_bytes):
    """Yield LF-terminated rows from a sealed/chain history stream via bounded block reads.

    Reads at most _NARROW_HISTORY_BLOCK_BYTES per call and never past total_bytes,
    keeping exact byte accounting, max-row bounds, and cooperative cancellation checks.
    """
    read_offset, chunk, pos, pending = 0, b'', 0, bytearray()
    while True:
        _check_idle_cancelled()
        if pos >= len(chunk):
            if read_offset >= total_bytes:
                if pending:
                    raise ValueError('row_bounds')
                return
            want = min(total_bytes - read_offset, _NARROW_HISTORY_BLOCK_BYTES)
            data = absent._budgeted_read(stream, want, budget)
            if not data or len(data) > total_bytes - read_offset:
                raise ValueError('row_bounds')
            read_offset += len(data)
            chunk, pos = data, 0
        nl = chunk.find(b'\n', pos)
        if nl == -1:
            if len(pending) + (len(chunk) - pos) > _NARROW_MAX_ROW_BYTES:
                raise ValueError('row_bounds')
            pending.extend(chunk[pos:])
            pos = len(chunk)
            continue
        if len(pending) + (nl + 1 - pos) > _NARROW_MAX_ROW_BYTES:
            raise ValueError('row_bounds')
        if pending:
            pending.extend(chunk[pos:nl + 1])
            line = bytes(pending)
            pending.clear()
        else:
            line = chunk[pos:nl + 1]
        pos = nl + 1
        yield line


def _history_event_for_ref(line, starts_at_zero, ref, *, absent=None):
    if absent is None:
        _, absent = _narrow_dependencies()
    matches = [event for event in absent._history_line_events(line, starts_at_zero=starts_at_zero)
               if hmac.compare_digest(_sha(_canonical(event)), ref)]
    if len(matches) != 1:
        raise ValueError('event_ref')
    return matches[0]


def _narrow_row_index(context, references, *, source_budget=None):
    """Scan and hash the entire prefix during build; retain only row locations."""
    _check_idle_cancelled()
    bridge, absent = _narrow_dependencies()
    cursor = context['messages']['end_cursor']
    expected = context['decision']['source_prefix']['sha256']
    entries, digest, offset = {}, hashlib.sha256(), 0
    is_history = _is_history(cursor)
    with _narrow_stream(context, bridge, absent, source_budget) as (stream, budget):
        if is_history:
            seen_pair = False
            for line in _narrow_history_lines(stream, absent, budget, cursor.offset):
                _check_idle_cancelled()
                remaining = cursor.offset - offset
                if (not line or len(line) > remaining or len(line) > _NARROW_MAX_ROW_BYTES
                        or not line.endswith(b'\n')):
                    raise ValueError('row_bounds')
                parsed = absent._history_line_events(line, starts_at_zero=(offset == 0))
                if len(parsed) == 2:
                    if seen_pair:
                        raise ValueError('duplicate_history_pair')
                    seen_pair = True
                for event in parsed:
                    ref = _sha(_canonical(event))
                    if ref in references and ref not in entries:
                        entries[ref] = {'offset': offset, 'length': len(line), 'raw_sha256': _sha(line)}
                digest.update(line)
                offset += len(line)
        else:
            while offset < cursor.offset:
                _check_idle_cancelled()
                remaining = cursor.offset - offset
                line = absent._budgeted_read(stream, min(remaining, _NARROW_MAX_ROW_BYTES) + 1,
                                             budget, line=True)
                if (not line or len(line) > remaining or len(line) > _NARROW_MAX_ROW_BYTES
                        or not line.endswith(b'\n')):
                    raise ValueError('row_bounds')
                parsed = bridge._parse_rows(line, starts_at_zero=(offset == 0))
                if len(parsed) != 1:
                    raise ValueError('row_count')
                ref = _sha(_canonical(parsed[0]))
                if ref in references and ref not in entries:
                    entries[ref] = {'offset': offset, 'length': len(line), 'raw_sha256': _sha(line)}
                digest.update(line)
                offset += len(line)
    if offset != cursor.offset or not hmac.compare_digest(digest.hexdigest(), expected) or set(entries) != references:
        raise ValueError('source_index_mismatch')
    return entries


def _freeze_json(value):
    """Retain validated JSON without exposing mutable cached containers."""
    if type(value) is dict:
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})
    if type(value) is list:
        return tuple(_freeze_json(item) for item in value)
    return value


def _thaw_json(value):
    if type(value) is MappingProxyType:
        return {key: _thaw_json(item) for key, item in value.items()}
    if type(value) is tuple:
        return [_thaw_json(item) for item in value]
    return value


class _NarrowReadGate:
    """One opt-in read bound to a separately pinned deployment manifest.

    The caller must independently authorize the deployment-manifest SHA. This
    gate proves consistency with that pin, not publisher or sender identity.
    The deployment process must include the generated narrow manifest itself.
    """
    def __init__(self, bundle_root, expected_manifest, values):
        if (type(bundle_root) is not str or not Path(bundle_root).is_absolute()
                or not _hex(expected_manifest)):
            raise ValueError('deployment_anchor')
        self._root, self._pin = Path(bundle_root), expected_manifest
        self._descriptor = values['descriptor_sha256']
        self._memory = values['memory_sha256']
        self._selection = None
        self._deployment_raw = self._manifest_raw = self._projection_raw = None
        self._deployment = self._manifest_value = self._projection_value = None
        self._coverage = None

    def _manifest(self):
        _, absent = _narrow_dependencies()
        absent._plain(self._root, directory=True)
        raw = absent._read_pinned(self._root / 'deployment-manifest.json', self._pin, 4 * 1024 * 1024)
        if self._deployment_raw is None or not hmac.compare_digest(raw, self._deployment_raw):
            deployment = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)
            if (type(deployment) is not dict or type(deployment.get('schema_version')) is not int
                    or deployment['schema_version'] != 1 or type(deployment.get('files')) is not dict):
                raise ValueError('deployment_manifest')
            self._deployment_raw, self._deployment = raw, _freeze_json(deployment)
        deployment = self._deployment
        digest = deployment['files'].get(_NARROW_MANIFEST_NAME)
        if not _hex(digest):
            raise ValueError('manifest_not_anchored')
        path = self._root / _NARROW_MANIFEST_NAME
        size = os.lstat(path).st_size
        raw = absent._read_pinned(path, digest, size)
        if self._manifest_raw is None or not hmac.compare_digest(raw, self._manifest_raw):
            manifest = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)
            if (type(manifest) is not dict or _canonical(manifest) != raw
                    or set(manifest) != {'schema', 'authority', 'source_prefix', 'source_locations', 'projection_sha256',
                                         'decision_sha256', 'descriptor_sha256', 'memory_sha256', 'entries'}
                    or manifest['schema'] != _NARROW_SCHEMA or manifest['authority'] != 'none'
                    or manifest['descriptor_sha256'] != self._descriptor or manifest['memory_sha256'] != self._memory
                    or type(manifest['entries']) is not dict):
                raise ValueError('narrow_manifest')
            self._manifest_raw, self._manifest_value = raw, _freeze_json(manifest)
            self._coverage = None
        return self._manifest_value

    def verify_snapshot(self, snapshot, *, _return_projection=True):
        if type(snapshot) is not dict:
            raise ValueError('snapshot')
        inputs = dict(snapshot)
        raw, digest = inputs.pop('projection_bytes', None), inputs.pop('projection_sha256', None)
        if type(raw) is not bytes or not raw or not _hex(digest) or not hmac.compare_digest(_sha(raw), digest):
            raise ValueError('projection_pin')
        context = _inputs(inputs, complete_source=True)
        if self._projection_raw is None or not hmac.compare_digest(raw, self._projection_raw):
            projection = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)
            if (_serialized(projection) != raw or type(projection) is not dict
                    or projection.get('schema') != _ALL_TASK_COMBINED_SCHEMA
                    or type(projection.get('messages')) is not dict
                    or projection['messages'].get('schema') != _ALL_TASK_MESSAGE_SCHEMA
                    or type(projection['messages'].get('records')) is not list):
                raise ValueError('projection_schema')
            self._projection_raw, self._projection_value = raw, _freeze_json(projection)
            self._coverage = None
        projection = self._projection_value
        manifest = self._manifest()
        cursor = context['messages']['end_cursor']
        anchored = dict(context['decision']['source_prefix'], file_identity=cursor.file_identity)
        locations = {'log': context['messages']['source_path'], 'generation': context['messages']['generation_path']}
        if (manifest['source_prefix'] != anchored or manifest['source_locations'] != locations
                or manifest['projection_sha256'] != digest
                or manifest['decision_sha256'] != context['decision_sha256']):
            raise ValueError('manifest_binding')
        cacheable_manifest = type(manifest) is MappingProxyType and self._manifest_raw is not None
        if not cacheable_manifest or self._coverage != (id(self._projection_raw), id(self._manifest_raw), cursor.offset):
            refs = set()
            for record in projection['messages']['records']:
                _check_idle_cancelled()
                refs.add(record['provenance']['source_event_ref'])
            if (set(manifest['entries']) != refs or any(not _hex(ref) for ref in refs)):
                raise ValueError('manifest_coverage')
            for entry in manifest['entries'].values():
                _check_idle_cancelled()
                if (type(entry) not in (dict, MappingProxyType) or set(entry) != {'offset', 'length', 'raw_sha256'}
                        or type(entry['offset']) is not int or type(entry['length']) is not int
                        or entry['offset'] < 0 or not 0 < entry['length'] <= 4 * 1024 * 1024
                        or entry['offset'] + entry['length'] > cursor.offset or not _hex(entry['raw_sha256'])):
                    raise ValueError('entry_bounds')
            self._coverage = ((id(self._projection_raw), id(self._manifest_raw), cursor.offset)
                              if cacheable_manifest else None)
        _check_narrow_source(context)
        report = {'status': 'MATCH', 'projection_sha256': digest, 'decision_sha256': context['decision_sha256'],
                  'source_prefix': dict(context['decision']['source_prefix']), 'doc_commit': None,
                  'operator_scope_authorization': 'UNKNOWN', 'required_release_task_list_sha256': None}
        return (_thaw_json(projection) if _return_projection else projection), context, report

    def _resolve(self, results, query_utc, snapshot, *, source_budget=None):
        when = _utc(query_utc) - dt.timedelta(seconds=1)
        if type(results) is not list or len(results) > 100:
            raise ValueError('results')
        projection, context, _ = self.verify_snapshot(snapshot)
        manifest = self._manifest()
        matches = {}
        for record in projection['messages']['records']:
            _check_idle_cancelled()
            key = (_sha(record['provenance']['event_ref'].encode()), _sha(record['record_id'].encode()))
            matches.setdefault(key, []).append(record)
        bridge, absent = _narrow_dependencies()
        cursor, policy = context['messages']['end_cursor'], context['policy']
        output, seen = [], set()
        with _narrow_stream(context, bridge, absent, source_budget) as (stream, budget):
            for item in results:
                _check_idle_cancelled()
                if (type(item) is not dict or set(item) != {'ref_sha256', 'doc_id_sha256', 'ref_kind', 'canonical_event'}
                        or not _hex(item['ref_sha256']) or not _hex(item['doc_id_sha256'])
                        or item['ref_kind'] != 'sha256_of_projected_metadata' or item['canonical_event'] is not False):
                    raise ValueError('result')
                key = item['ref_sha256'], item['doc_id_sha256']
                records = matches.get(key, [])
                if len(records) != 1:
                    raise ValueError('unresolved')
                record = records[0]
                if _utc(record['provenance']['available_utc']) >= when:
                    raise ValueError('not_visible')
                ref = record['provenance']['source_event_ref']
                entry = manifest['entries'][ref]
                if entry['offset']:
                    stream.seek(entry['offset'] - 1)
                    if absent._budgeted_read(stream, 1, budget) != b'\n':
                        raise ValueError('line_start')
                stream.seek(entry['offset'])
                line = absent._budgeted_read(stream, entry['length'], budget)
                if (len(line) != entry['length'] or not line.endswith(b'\n') or b'\n' in line[:-1]
                        or not hmac.compare_digest(_sha(line), entry['raw_sha256'])):
                    raise ValueError('row_changed')
                if _is_history(cursor):
                    row = _history_event_for_ref(line, entry['offset'] == 0, ref, absent=absent)
                else:
                    rows = bridge._parse_rows(line, starts_at_zero=(entry['offset'] == 0))
                    if len(rows) != 1 or not hmac.compare_digest(_sha(_canonical(rows[0])), ref):
                        raise ValueError('event_ref')
                    row = rows[0]
                fields = _fields(row, policy, context['roster'])
                if (type(fields) is not dict or ref in policy['removed_source_refs']
                        or ('approved_source_refs' in policy and ref not in policy['approved_source_refs'])):
                    raise ValueError('policy')
                verdict, screened = _classify_with_policy(row.get('message'), policy['max_message_chars'], context['private'])
                if verdict != 'KEEP':
                    raise ValueError('screen')
                chunks = chunk(screened, policy['max_chunk_chars'])
                index = record['provenance']['chunk_index']
                if type(index) is not int or not 0 <= index < len(chunks) or _record(ref, fields, chunks, index) != record:
                    raise ValueError('chunk_changed')
                decoded = decode_text(record['stored_text'])
                verdict, text = _classify_with_policy(decoded, MAX_MESSAGE_CHARS, context['private'])
                if verdict != 'KEEP' or text != record['stored_text']:
                    raise ValueError('result_screen')
                if key not in seen:
                    output.append(dict(item, stored_text=text, source_reference={
                        'sha256': ref, 'kind': 'sha256_of_canonical_event_json',
                        'verified': 'MATCH_SELECTED_ROW', 'sender_authentication': 'UNKNOWN'}))
                    seen.add(key)
        return output

    def resolve(self, results, query_utc, snapshot):
        output = self._resolve(results, query_utc, snapshot)
        self._selection = (_canonical(results), query_utc, _canonical(output))
        return output

    def recheck_selection(self, snapshot):
        if self._selection is not None:
            raw, query_utc, expected = self._selection
            results = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_pairs, parse_constant=_bad_constant)
            if not hmac.compare_digest(_canonical(self._resolve(results, query_utc, snapshot)), expected):
                raise ValueError('selected_result_changed')


def query_narrow_content_snapshot(*, bundle_root=None, expected_deployment_manifest_sha256=None, **inputs):
    """Opt in to selected-row source checks with an independently trusted deployment pin.

    The pin must be supplied by a separately authorized caller; an arbitrary
    manifest and its self-reported hash do not establish operator authority.
    Unselected source corruption may be detected only by the next full build.
    """
    def run():
        gate = _NarrowReadGate(bundle_root, expected_deployment_manifest_sha256, inputs)
        return _query_complete_content_snapshot(inputs, _narrow=gate)
    return _provider_result(run)


def query_complete_content_snapshot(**inputs):
    """Opt-in complete-source query; materializes data and grants no authority."""
    return _provider_result(lambda: _query_complete_content_snapshot(inputs))


def query_content_snapshot(**inputs):
    """Explicit frozen query; no provider construction, native import or writes.

    This implements the mathematical Q4 v1.2 rule over verified index-provider
    reconstructions, using Python scalar arithmetic. Native float32 numerical
    parity, actual provider/code/assets authenticity, isolation and deployment
    remain unproven. Metadata identity is not authentication. The caller must
    supply only independently authorized providers and runtime inputs. Provider
    methods are synchronous; the caller owns external deadlines and memory
    controls. This API installs no process watchdog.
    """
    output, problem = None, None
    succeeded = False
    try:
        output = _query_content_snapshot(inputs)
        succeeded = True
    except BaseException as exc:
        problem = exc
    inputs = None
    if not succeeded:
        output = None
        cancellation = _provider_cancellation(problem)
        problem = None
        if cancellation is not None:
            raise cancellation from None
        _deny()
    return output


def validate_content_snapshot(**snapshot):
    """MATCH only on exact pinned v2 bytes re-derived from the anchored source."""
    report = None
    succeeded = False
    stopped = False
    try:
        _, context, report = _verified(snapshot)
        context = None
        succeeded = True
    except Exception as exc:
        stopped = _is_active_idle_cancel_error(exc)
    snapshot = None
    if not succeeded:
        if stopped:
            raise ValueError("owner_stopping") from None
        _deny()
    return report


def resolve_content_results(results, query_utc, *, _complete=False, **snapshot):
    """Revalidate, resolve exact visible hash pairs, rescreen and recheck source.

    The source_reference names canonical event JSON, never the raw JSONL line
    or authenticated sender. Only an exact re-derived record can supply it;
    the backend cannot inject a reference sidecar or text.
    """
    output = None
    succeeded = False
    stopped = False
    try:
        when = _utc(query_utc) - dt.timedelta(seconds=1)
        if type(results) is not list or len(results) > 100:
            raise ValueError("invalid_results")
        if type(_complete) is not bool:
            raise ValueError("invalid_complete_mode")
        projection, context, report = (_verified_complete(snapshot) if _complete else _verified(snapshot))
        matches = {}
        for record in projection["messages"]["records"]:
            _check_idle_cancelled()
            key = (_sha(record["provenance"]["event_ref"].encode()), _sha(record["record_id"].encode()))
            matches.setdefault(key, []).append(record)
        output, seen = [], set()
        for item in results:
            _check_idle_cancelled()
            if (type(item) is not dict or set(item) != {"ref_sha256", "doc_id_sha256", "ref_kind", "canonical_event"}
                    or not _hex(item["ref_sha256"]) or not _hex(item["doc_id_sha256"])
                    or item["ref_kind"] != "sha256_of_projected_metadata" or item["canonical_event"] is not False):
                raise ValueError("invalid_result")
            key = item["ref_sha256"], item["doc_id_sha256"]
            resolved = matches.get(key, [])
            if len(resolved) != 1:
                raise ValueError("result_unresolved")
            record = resolved[0]
            if _utc(record["provenance"]["available_utc"]) >= when:
                raise ValueError("result_not_visible")
            decoded = decode_text(record["stored_text"])
            verdict, text = _classify_with_policy(decoded, MAX_MESSAGE_CHARS, context["private"])
            if verdict != "KEEP" or text != record["stored_text"]:
                raise ValueError("result_screen_refused")
            if key not in seen:
                output.append(dict(item, stored_text=text, source_reference={
                    "sha256": record["provenance"]["source_event_ref"],
                    "kind": "sha256_of_canonical_event_json", "verified": "MATCH_WITHIN_PREFIX",
                    "sender_authentication": "UNKNOWN"}))
                seen.add(key)
        # Do not let a source/generation change after MATCH turn a stale hit
        # into a fresh claim. Same-user ABA and publisher authority stay unknown.
        _, final_context, final_report = (_verified_complete(snapshot) if _complete else _verified(snapshot))
        if report != final_report:
            raise ValueError("source_changed")
        context = final_context = projection = matches = None
        succeeded = True
    except Exception as exc:
        stopped = _is_active_idle_cancel_error(exc)
    snapshot = results = query_utc = None
    if not succeeded:
        output = None
        if stopped:
            raise ValueError("owner_stopping") from None
        _deny()
    return output
