#!/usr/bin/env python3
"""wd_meter_claude.py - Study-W1 Stage 0 usage adapter for Claude Code session logs.

What it does
    Reads one or more session log files (JSON lines) of ONE leased session and
    returns the token usage of that session, or "unknown". It never guesses:
    anything it does not recognise makes the whole run unknown, and an unknown
    run has no numbers at all (usage is null, never 0).

Counting rules (each one has a synthetic trap fixture under tests/fable-5/)
    1. A call is one request-start row (type "api-request") paired with the
       usage rows (type "assistant") that point to it through requestRef.
    2. The log repeats the usage row of one message several times. Rows are
       grouped by message id and counted ONCE; all rows of a group must agree.
       A request-start row, however, may appear once only: feeding the same
       file twice, or two overlapping copies, is refused.
    3. Every request-start row must have a usage row. A call that started and
       left no usage row makes the run unknown. (Summing usage rows alone would
       silently miss such calls.)
    4. A usage row with all counters zero, or a locally written error row, is
       an unknown call, not a free one.
    5. Unknown field names in the message or its usage object, a value never
       seen before, a CLI version other than the expected one, a second model,
       a row of another session, an unreadable or cut line: all unknown.
    6. Thinking tokens are reported beside the output tokens and are NOT added:
       they are a part of the output count.

What it reads
    Only the field names and the numeric and identifying fields listed below.
    Text content is dropped while each line is parsed and is never stored,
    compared or written out.

What it cannot show (stated so nobody reads more into an "ok")
    - It trusts the log file. A participant that can write its own log can
      forge it; Stage 1 must reconcile against an account total taken in an
      exclusive window, or keep the log out of the participant's reach.
    - A call killed before the CLI wrote its request-start row leaves no
      trace here; the supervisor's own lease record has to cover that.
    - Calls made by helper processes that write to other files are counted
      only if those files are passed in too.
    - The field list was taken from CLI versions 2.1.337, 2.1.346 and 2.1.355
      (key names and counts only). Other versions are refused until checked.

Mapping to wd.study.meter_row.v1 usage
    input_tokens  = uncached input + cache write + cache read
    output_tokens = output (thinking inside)
    total_tokens  = input_tokens + output_tokens

Python standard library only. No repository imports. No network. No account.
"""
import argparse
import hashlib
import json
import sys

ADAPTER = "wd_meter_claude"
ADAPTER_VERSION = "1.0.0"
VENDOR = "claude"
PROFILE = "claude-code-session-log/2026-12-27"

# Field names whose values are text we must never keep.
_DROP_VALUE_KEYS = frozenset((
    "content", "text", "thinking", "signature", "input", "command", "prompt",
    "lastPrompt", "body", "blob", "messages", "system", "tools", "summary",
    "description", "title", "toolUseResult", "diagnostics",
))

_MESSAGE_KEYS = frozenset((
    "container", "content", "context_management", "diagnostics", "id",
    "input_transformations", "model", "role", "stop_details", "stop_reason",
    "stop_sequence", "type", "usage",
))
_USAGE_KEYS = frozenset((
    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
    "output_tokens", "output_tokens_details", "server_tool_use", "service_tier",
    "cache_creation", "inference_geo", "iterations", "speed", "fallback_credit",
))
_COUNTERS = ("input_tokens", "cache_creation_input_tokens",
             "cache_read_input_tokens", "output_tokens")
_DETAIL_KEYS = frozenset(("thinking_tokens",))
_TOOL_KEYS = frozenset(("web_search_requests", "web_fetch_requests"))
_CACHE_KEYS = frozenset(("ephemeral_1h_input_tokens", "ephemeral_5m_input_tokens"))
_ITER_KEYS = frozenset(_COUNTERS) | frozenset(("cache_creation", "type"))
_ENDINGS = frozenset(("end_turn", "tool_use", "max_tokens", "stop_sequence",
                      "pause_turn", "refusal"))
_ERROR_MODEL = "<synthetic>"


class _Refuse(Exception):
    """One reason why the run is unknown."""

    def __init__(self, reason, where=""):
        Exception.__init__(self, reason)
        self.reason = reason
        self.where = where


def _pairs_hook(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise _Refuse("invalid_line", "same key twice")
        out[key] = None if key in _DROP_VALUE_KEYS else value
    return out


def _no_constant(name):
    raise _Refuse("invalid_line", "not a number")


def _parse_line(raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _Refuse("invalid_line", "not utf-8")
    if not text.strip():
        raise _Refuse("invalid_line", "blank line")
    try:
        obj = json.loads(text, object_pairs_hook=_pairs_hook, parse_constant=_no_constant)
    except _Refuse:
        raise
    except (ValueError, RecursionError):
        raise _Refuse("invalid_line", "not json")
    if not isinstance(obj, dict):
        raise _Refuse("invalid_line", "not an object")
    return obj


def _count(value, where):
    # bool is a subclass of int in Python: refuse it explicitly.
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _Refuse("bad_counter", where)
    return value


def _only_keys(obj, allowed, where):
    if not isinstance(obj, dict):
        raise _Refuse("missing_field", where)
    for key in obj:
        if key not in allowed:
            raise _Refuse("unknown_field", where + "." + str(key))


def _need(obj, key, where):
    if key not in obj:
        raise _Refuse("missing_field", where + "." + key)
    return obj[key]


def _text(value, where):
    if not isinstance(value, str) or not value:
        raise _Refuse("missing_field", where)
    return value


def _read_usage(usage):
    """Validate one usage object; return the tuple that must agree across repeats."""
    _only_keys(usage, _USAGE_KEYS, "usage")
    for key in _USAGE_KEYS:
        _need(usage, key, "usage")
    inp, cwrite, cread, out = (_count(usage[k], "usage." + k) for k in _COUNTERS)

    detail = usage["output_tokens_details"]
    _only_keys(detail, _DETAIL_KEYS, "usage.output_tokens_details")
    think = _count(_need(detail, "thinking_tokens", "usage.output_tokens_details"),
                   "usage.output_tokens_details.thinking_tokens")

    tools = usage["server_tool_use"]
    _only_keys(tools, _TOOL_KEYS, "usage.server_tool_use")
    searches = _count(_need(tools, "web_search_requests", "usage.server_tool_use"),
                      "usage.server_tool_use.web_search_requests")
    fetches = _count(_need(tools, "web_fetch_requests", "usage.server_tool_use"),
                     "usage.server_tool_use.web_fetch_requests")

    if inp + cwrite + cread + out == 0:
        raise _Refuse("error_row_without_usage", "all counters zero")

    for key in ("service_tier", "inference_geo", "speed"):
        if not isinstance(usage[key], str):
            raise _Refuse("unseen_value", "usage." + key)
    if usage["fallback_credit"] is not None:
        raise _Refuse("unseen_value", "usage.fallback_credit")

    parts = usage["cache_creation"]
    _only_keys(parts, _CACHE_KEYS, "usage.cache_creation")
    part_sum = sum(_count(_need(parts, k, "usage.cache_creation"), "usage.cache_creation." + k)
                   for k in sorted(_CACHE_KEYS))
    if part_sum != cwrite:
        raise _Refuse("inconsistent_usage", "cache parts")
    if think > out:
        raise _Refuse("inconsistent_usage", "thinking above output")

    steps = usage["iterations"]
    if not isinstance(steps, list) or not steps:
        raise _Refuse("unseen_value", "usage.iterations")
    sums = [0, 0, 0, 0]
    for step in steps:
        _only_keys(step, _ITER_KEYS, "usage.iterations[]")
        if _need(step, "type", "usage.iterations[]") != "message":
            raise _Refuse("unseen_value", "usage.iterations[].type")
        for n, key in enumerate(_COUNTERS):
            sums[n] += _count(_need(step, key, "usage.iterations[]"), "usage.iterations[]." + key)
        inner = _need(step, "cache_creation", "usage.iterations[]")
        _only_keys(inner, _CACHE_KEYS, "usage.iterations[].cache_creation")
        inner_sum = sum(_count(_need(inner, k, "usage.iterations[].cache_creation"),
                               "usage.iterations[].cache_creation." + k)
                        for k in sorted(_CACHE_KEYS))
        if inner_sum != step["cache_creation_input_tokens"]:
            raise _Refuse("inconsistent_usage", "iteration cache parts")
    if sums != [inp, cwrite, cread, out]:
        raise _Refuse("inconsistent_usage", "iterations")

    return (inp, cwrite, cread, out, think, searches, fetches,
            usage["service_tier"], usage["speed"])


def _empty_detail(reasons, files=None):
    return {
        "adapter": ADAPTER,
        "adapter_version": ADAPTER_VERSION,
        "profile": PROFILE,
        "vendor": VENDOR,
        "status": "unknown",
        "reason": ",".join(sorted(reasons)),
        "reasons": sorted(reasons),
        "session_id": None,
        "model": None,
        "usage": None,
        "native": None,
        "calls_counted": None,
        "detail": None,
        "sources": files or [],
    }


def meter_rows(rows, expect_cli_version, expect_model=None, expect_session_id=None):
    """Meter already parsed rows (content already dropped). Returns a detail dict."""
    reasons = set()
    where = {}

    def refuse(reason, at=""):
        reasons.add(reason)
        where.setdefault(reason, at)

    starts = {}          # request id -> True
    by_message = {}      # message id -> dict
    message_of_ref = {}  # request id -> message id
    sessions = set()
    row_types = {}
    usage_rows = 0
    refused_refs = set()  # request ids whose usage row was read but refused

    for row in rows:
        if not isinstance(row, dict):
            refuse("invalid_line", "not an object")
            continue
        kind = row.get("type")
        if not isinstance(kind, str):
            refuse("invalid_line", "row without type")
            continue
        row_types[kind] = row_types.get(kind, 0) + 1
        if kind not in ("api-request", "assistant"):
            continue
        link = row.get("requestRef") if kind == "assistant" else None
        try:
            session = _text(row.get("sessionId"), kind + ".sessionId")
            sessions.add(session)
            if expect_session_id is not None and session != expect_session_id:
                raise _Refuse("session_mismatch", kind)
            if _text(row.get("version"), kind + ".version") != expect_cli_version:
                raise _Refuse("cli_version_mismatch", kind)
            if kind == "api-request":
                rid = _text(row.get("id"), "api-request.id")
                if rid in starts:
                    raise _Refuse("request_link_conflict", "request start twice")
                starts[rid] = True
                continue

            usage_rows += 1
            msg = row.get("message")
            _only_keys(msg, _MESSAGE_KEYS, "message")
            for key in ("id", "model", "stop_reason", "usage"):
                _need(msg, key, "message")
            mid = _text(msg["id"], "message.id")
            model = _text(msg["model"], "message.model")
            if model == _ERROR_MODEL or row.get("isApiErrorMessage"):
                raise _Refuse("error_row_without_usage", "error row")
            key = _read_usage(msg["usage"])
            ending = msg["stop_reason"]
            if ending is None:
                raise _Refuse("unfinished_message", mid)
            if ending not in _ENDINGS:
                raise _Refuse("unseen_value", "message.stop_reason")
            ref = _text(row.get("requestRef"), "assistant.requestRef")
            seen = by_message.get(mid)
            if seen is None:
                other = message_of_ref.get(ref)
                if other is not None and other != mid:
                    raise _Refuse("request_link_conflict", "one request, two messages")
                message_of_ref[ref] = mid
                by_message[mid] = {"key": key, "ref": ref, "model": model,
                                   "ending": ending, "rows": 1}
            else:
                if seen["ref"] != ref:
                    raise _Refuse("request_link_conflict", "one message, two requests")
                if seen["key"] != key or seen["model"] != model or seen["ending"] != ending:
                    raise _Refuse("repeated_rows_disagree", mid)
                seen["rows"] += 1
        except _Refuse as stop:
            refuse(stop.reason, stop.where)
            if isinstance(link, str):
                refused_refs.add(link)

    if len(sessions) > 1:
        refuse("session_mismatch", "more than one session")
    for ref in message_of_ref:
        if ref not in starts:
            refuse("usage_without_request_start", ref)
    for rid in starts:
        if rid not in message_of_ref and rid not in refused_refs:
            refuse("started_call_without_usage", rid)
    models = sorted({m["model"] for m in by_message.values()})
    if len(models) > 1 or (expect_model is not None and models and models != [expect_model]):
        refuse("model_mismatch", ",".join(models))
    if not by_message and not reasons:
        refuse("no_calls_observed", "")

    detail = {
        "row_types_seen": dict(sorted(row_types.items())),
        "usage_rows": usage_rows,
        "request_start_rows": len(starts),
        "distinct_messages": len(by_message),
        "duplicate_rows_folded": usage_rows - len(by_message) if not reasons else None,
        "first_place_per_reason": {k: where[k] for k in sorted(where)},
    }
    if reasons:
        out = _empty_detail(reasons)
        out["detail"] = detail
        return out

    native = {"input_tokens": 0, "cache_creation_input_tokens": 0,
              "cache_read_input_tokens": 0, "output_tokens": 0,
              "thinking_tokens": 0, "web_search_requests": 0, "web_fetch_requests": 0}
    for m in by_message.values():
        k = m["key"]
        native["input_tokens"] += k[0]
        native["cache_creation_input_tokens"] += k[1]
        native["cache_read_input_tokens"] += k[2]
        native["output_tokens"] += k[3]
        native["thinking_tokens"] += k[4]
        native["web_search_requests"] += k[5]
        native["web_fetch_requests"] += k[6]
    all_in = (native["input_tokens"] + native["cache_creation_input_tokens"]
              + native["cache_read_input_tokens"])
    return {
        "adapter": ADAPTER,
        "adapter_version": ADAPTER_VERSION,
        "profile": PROFILE,
        "vendor": VENDOR,
        "status": "ok",
        "reason": "ok",
        "reasons": [],
        "session_id": sorted(sessions)[0],
        "model": models[0],
        "usage": {"input_tokens": all_in,
                  "output_tokens": native["output_tokens"],
                  "total_tokens": all_in + native["output_tokens"]},
        "native": native,
        "calls_counted": len(by_message),
        "detail": detail,
        "sources": [],
    }


def parse_claude(rows, expect_cli_version, expect_model=None, expect_session_id=None):
    """Same contract as the supervisor's parse_codex: a usage dict, or None for unknown."""
    try:
        result = meter_rows(rows, expect_cli_version, expect_model, expect_session_id)
    except Exception:
        return None
    return result["usage"] if result["status"] == "ok" else None


def load_claude_events(paths):
    """Read log files into rows for parse_claude, text content already dropped.

    Returns None when any file is unreadable or any line is cut, blank, not
    JSON, not an object, holds one key twice or holds a non-number: a caller
    must treat None as unknown and must not fall back to its own reader.
    """
    files, rows, early = _load(paths)
    return None if early else rows


def _load(paths):
    files = []
    rows = []
    early = set()
    if not paths:
        early.add("log_unreadable")
    for path in paths:
        try:
            with open(path, "rb") as handle:
                blob = handle.read()
        except OSError:
            early.add("log_unreadable")
            files.append({"path": str(path), "sha256": None, "bytes": None})
            continue
        files.append({"path": str(path), "sha256": hashlib.sha256(blob).hexdigest(),
                      "bytes": len(blob)})
        if blob and not blob.endswith(b"\n"):
            early.add("invalid_line")  # the last line was cut
        body = blob[:-1] if blob.endswith(b"\n") else blob
        if not body:
            continue
        for raw in body.split(b"\n"):
            try:
                rows.append(_parse_line(raw[:-1] if raw.endswith(b"\r") else raw))
            except _Refuse as stop:
                early.add(stop.reason)
    return files, rows, early


def meter_logs(paths, expect_cli_version, expect_model=None, expect_session_id=None):
    """Read log files of one session and meter them. Never raises on bad input."""
    files, rows, early = _load(paths)
    try:
        result = meter_rows(rows, expect_cli_version, expect_model, expect_session_id)
    except Exception:  # fail closed on anything this file did not foresee
        result = _empty_detail({"adapter_error"})
    reasons = set(result["reasons"]) | early
    if "invalid_line" in early or "log_unreadable" in early:
        # With a line or a file lost, pairing cannot be judged: name the cause only.
        reasons -= {"started_call_without_usage", "usage_without_request_start"}
    if len(reasons) > 1:
        reasons.discard("no_calls_observed")
    if reasons and (result["status"] == "ok" or reasons != set(result["reasons"])):
        detail = result.get("detail")
        result = _empty_detail(reasons)
        result["detail"] = detail
        if detail is not None:
            detail["duplicate_rows_folded"] = None
    result["sources"] = files
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Meter the token usage of one Claude Code session log, or report unknown.")
    parser.add_argument("--log", action="append", required=True,
                        help="session log file (JSON lines); repeat for every file of the session")
    parser.add_argument("--expect-cli-version", required=True,
                        help="CLI version the study froze; any other version is refused")
    parser.add_argument("--expect-model", help="model the study froze for this slot")
    parser.add_argument("--expect-session-id", help="session the supervisor leased")
    parser.add_argument("--out", help="write the result here instead of standard output")
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 3
    result = meter_logs(args.log, args.expect_cli_version, args.expect_model,
                        args.expect_session_id)
    text = json.dumps(result, indent=1, sort_keys=True) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)
    return 0 if result["status"] == "ok" else 2


if __name__ == "__main__":
    sys.exit(main())
