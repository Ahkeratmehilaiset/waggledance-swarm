#!/usr/bin/env python3
"""Deterministic generator for the synthetic trap fixtures of wd_meter_claude.py.

Study-W1 Stage 0. Every row here is invented. No row was copied from a real
session log: only the KEY NAMES mirror what a Claude Code session log holds
(checked on 2026-12-27 by reading key names and counts only).

Run:  python -I -B make_fixtures.py [--check]
  default  writes fixtures/*.jsonl and expected.json beside this file
  --check  regenerates in memory and fails if a file on disk differs

Python standard library only. No repository imports.
"""
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "fixtures")

SID = "00000000-0000-4000-8000-0000000000a1"
VER = "9.9.1"
MODEL = "synthetic-model-x1"
MARKER = "W1-SYNTHETIC-CONTENT-MARKER-MUST-NEVER-BE-EMITTED"


def req_id(i):
    return "00000000-0000-4000-9000-%012d" % i


def msg_id(i):
    return "msg_synthetic_%06d" % i


def ts(i):
    return "2026-01-01T00:%02d:%02d.000Z" % (i // 60, i % 60)


def usage(inp, cc, cr, out, think=0, cc_1h=None):
    if cc_1h is None:
        cc_1h = cc
    return {
        "input_tokens": inp,
        "cache_creation_input_tokens": cc,
        "cache_read_input_tokens": cr,
        "output_tokens": out,
        "output_tokens_details": {"thinking_tokens": think},
        "server_tool_use": {"web_search_requests": 0, "web_fetch_requests": 0},
        "service_tier": "standard",
        "cache_creation": {
            "ephemeral_1h_input_tokens": cc_1h,
            "ephemeral_5m_input_tokens": cc - cc_1h,
        },
        "inference_geo": "not_available",
        "iterations": [
            {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_input_tokens": cr,
                "cache_creation_input_tokens": cc,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": cc - cc_1h,
                    "ephemeral_1h_input_tokens": cc_1h,
                },
                "type": "message",
            }
        ],
        "speed": "standard",
        "fallback_credit": None,
    }


def api_request(i, version=VER, sid=SID):
    return {
        "type": "api-request",
        "sessionId": sid,
        "id": req_id(i),
        "timestamp": ts(i),
        "version": version,
        "querySource": "synthetic",
        "params": {"model": MODEL, "max_tokens": 1000},
    }


def assistant(i, use, row=0, version=VER, model=MODEL, stop="tool_use", sid=SID, ref=True, mid=None):
    o = {
        "type": "assistant",
        "uuid": "00000000-0000-4000-a000-%06d%06d" % (i, row),
        "parentUuid": None,
        "sessionId": sid,
        "timestamp": ts(i),
        "version": version,
        "isSidechain": False,
        "requestId": "req_synthetic_%06d" % i,
        "message": {
            "id": mid or msg_id(i),
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": MARKER}],
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": use,
        },
    }
    if ref:
        o["requestRef"] = req_id(i)
    return o


def other_rows():
    return [
        {"type": "user", "sessionId": SID, "timestamp": ts(0), "message": {"role": "user", "content": MARKER}},
        {"type": "system", "sessionId": SID, "timestamp": ts(0), "content": MARKER},
        {"type": "call-started", "sessionId": SID, "timestamp": ts(0), "name": "Tool", "input": {"command": MARKER}},
        {"type": "last-prompt", "sessionId": SID, "lastPrompt": MARKER},
    ]


def dump(rows):
    return "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=True) + "\n" for r in rows)


U1 = (100, 2000, 30000, 400, 150)
U2 = (120, 0, 32000, 90, 0)
U3 = (7, 500, 32500, 1200, 800)


def three_calls(dups=(1, 1, 1)):
    rows = []
    for i, (u, d) in enumerate(zip((U1, U2, U3), dups), start=1):
        rows.append(api_request(i))
        for r in range(d):
            rows.append(assistant(i, usage(*u), row=r, stop="end_turn" if i == 3 else "tool_use"))
    return rows


def totals(us):
    return {
        "input_tokens": sum(u[0] for u in us),
        "cache_creation_input_tokens": sum(u[1] for u in us),
        "cache_read_input_tokens": sum(u[2] for u in us),
        "output_tokens": sum(u[3] for u in us),
        "thinking_tokens": sum(u[4] for u in us),
    }


OK3 = {"status": "ok", "calls_counted": 3, "totals": totals((U1, U2, U3)), "reasons": []}


def unknown(*reasons):
    return {"status": "unknown", "totals": None, "reasons": sorted(reasons)}


def build():
    """Return {file name: text} and {fixture name: expected}."""
    files = {}
    exp = {}

    def add(name, text, expected, args=None, extra_logs=None):
        files[name + ".jsonl"] = text
        e = dict(expected)
        e["logs"] = [name + ".jsonl"] + list(extra_logs or [])
        e["args"] = list(args or [])
        exp[name] = e

    # --- runs that must be counted -------------------------------------
    add("t01_normal_one_row_per_call", dump(three_calls()), OK3)

    e = dict(OK3)
    e["usage_rows"] = 7
    e["duplicate_rows_folded"] = 4
    # What a naive per-row sum would report: the trap this adapter exists for.
    e["naive_row_sum_output_tokens"] = 4 * U1[3] + 2 * U2[3] + 1 * U3[3]
    add("t02_repeated_rows_per_message_id", dump(three_calls((4, 2, 1))), e)

    rows = other_rows() + three_calls((2, 1, 1)) + other_rows()
    add("t03_other_row_types_ignored", dump(rows), OK3)

    add("t04_content_is_never_emitted", dump(three_calls((1, 3, 1))), OK3)

    a = three_calls()[:4]          # calls 1 and 2
    b = three_calls((1, 1, 2))[4:]  # call 3
    files["t05_part_b.jsonl"] = dump(b)
    add("t05_session_in_two_files", dump(a), OK3, extra_logs=["t05_part_b.jsonl"])

    rows = [api_request(1)]
    u = usage(50, 1000, 10, 60, 20, cc_1h=400)
    it = u["iterations"][0]
    first = dict(it, input_tokens=20, output_tokens=25, cache_read_input_tokens=10,
                 cache_creation_input_tokens=1000)
    second = dict(it, input_tokens=30, output_tokens=35, cache_read_input_tokens=0,
                  cache_creation_input_tokens=0,
                  cache_creation={"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0})
    u["iterations"] = [first, second]
    rows.append(assistant(1, u, stop="end_turn"))
    add("t06_two_iterations_that_add_up", dump(rows),
        {"status": "ok", "calls_counted": 1, "totals": totals(((50, 1000, 10, 60, 20),)), "reasons": []})

    rows = [api_request(1), assistant(1, usage(10, 0, 0, 1000, 0), stop="max_tokens")]
    add("t07_cut_at_output_limit_is_counted", dump(rows),
        {"status": "ok", "calls_counted": 1, "totals": totals(((10, 0, 0, 1000, 0),)), "reasons": []})

    # --- runs that must be refused (status unknown, totals null) --------
    rows = three_calls()
    z = usage(0, 0, 0, 0, 0)
    z["service_tier"] = None
    z["speed"] = None
    z["iterations"] = None
    rows.append(assistant(4, z, model="<synthetic>", stop="stop_sequence", ref=False))
    add("t10_error_row_with_zero_usage", dump(rows), unknown("error_row_without_usage"))

    rows = three_calls() + [api_request(4)]
    add("t11_call_started_without_usage_row", dump(rows), unknown("started_call_without_usage"))

    rows = three_calls()
    rows[1]["message"]["usage"]["bonus_tokens"] = 5
    add("t12_unknown_usage_field", dump(rows), unknown("unknown_field"))

    rows = three_calls()
    rows[1]["message"]["usage"]["iterations"][0]["bonus_tokens"] = 5
    add("t13_unknown_field_inside_iterations", dump(rows), unknown("unknown_field"))

    rows = three_calls()
    rows[1]["message"]["second_usage"] = {"output_tokens": 9}
    add("t14_unknown_message_field", dump(rows), unknown("unknown_field"))

    rows = three_calls((2, 1, 1))
    rows[2]["message"]["usage"]["output_tokens"] += 1
    rows[2]["message"]["usage"]["iterations"][0]["output_tokens"] += 1
    add("t15_repeated_rows_disagree", dump(rows), unknown("repeated_rows_disagree"))

    rows = three_calls()
    rows[4] = api_request(3, version="9.9.2")
    rows[5]["version"] = "9.9.2"
    add("t16_cli_version_changed_mid_run", dump(rows), unknown("cli_version_mismatch"))

    text = dump(three_calls())
    add("t17_last_line_cut_off", text[: len(text) - 40], unknown("invalid_line"))

    rows = three_calls()
    rows[5]["message"]["stop_reason"] = None
    add("t18_message_without_ending", dump(rows), unknown("unfinished_message"))

    rows = three_calls()
    rows[5]["message"]["model"] = "synthetic-model-x2"
    add("t19_model_changed_mid_run", dump(rows), unknown("model_mismatch"), args=["--expect-model", MODEL])

    rows = three_calls()
    del rows[3]["message"]["usage"]["output_tokens"]
    add("t20_counter_missing", dump(rows), unknown("missing_field"))

    for n, bad in enumerate(("12", -5, True, 1.5, None)):
        rows = three_calls()
        rows[3]["message"]["usage"]["output_tokens"] = bad
        add("t21_counter_not_a_count_%d" % n, dump(rows), unknown("bad_counter"))

    rows = three_calls((2, 1, 1))
    rows[2]["requestRef"] = req_id(2)
    add("t22_one_message_two_requests", dump(rows), unknown("request_link_conflict"))

    rows = three_calls()
    rows[3]["message"]["id"] = msg_id(1)
    rows[3]["message"]["usage"] = usage(*U1)
    add("t23_one_message_id_under_two_requests", dump(rows), unknown("request_link_conflict"))

    add("t24_empty_log", "", unknown("no_calls_observed"))

    add("t25_only_other_rows", dump(other_rows()), unknown("no_calls_observed"))

    rows = three_calls()
    rows[1]["message"]["usage"]["iterations"][0]["output_tokens"] -= 1
    add("t26_iterations_do_not_add_up", dump(rows), unknown("inconsistent_usage"))

    rows = three_calls()
    rows[1]["message"]["usage"]["cache_creation"]["ephemeral_1h_input_tokens"] -= 1
    add("t27_cache_parts_do_not_add_up", dump(rows), unknown("inconsistent_usage"))

    rows = three_calls()
    rows[1]["message"]["usage"]["output_tokens_details"]["thinking_tokens"] = U1[3] + 1
    add("t28_thinking_above_output", dump(rows), unknown("inconsistent_usage"))

    text = dump(three_calls())
    text = text.replace('"output_tokens":400,', '"output_tokens":400,"output_tokens":1,', 1)
    add("t29_same_key_twice_in_one_object", text, unknown("invalid_line"))

    rows = three_calls()
    rows[3]["sessionId"] = "00000000-0000-4000-8000-0000000000b2"
    add("t30_row_of_another_session", dump(rows), unknown("session_mismatch"))

    rows = three_calls()
    del rows[2]  # the request-start row of call 2
    add("t31_usage_row_without_request_start", dump(rows), unknown("usage_without_request_start"))

    rows = three_calls()
    del rows[3]["requestRef"]
    add("t32_usage_row_without_request_link", dump(rows),
        unknown("missing_field", "started_call_without_usage"))

    text = dump(three_calls())
    lines = text.split("\n")
    lines.insert(2, "")
    add("t33_blank_line_inside", "\n".join(lines), unknown("invalid_line"))

    rows = three_calls()
    rows[1]["message"]["usage"]["fallback_credit"] = {"tokens": 10}
    add("t34_value_never_seen_before", dump(rows), unknown("unseen_value"))

    text = dump(three_calls()).replace('"output_tokens":90,', '"output_tokens":NaN,', 1)
    add("t35_not_a_number", text, unknown("invalid_line"))

    rows = three_calls()
    rows[2] = dict(rows[2])
    rows.insert(3, dict(rows[2]))
    add("t36_request_start_row_twice", dump(rows), unknown("request_link_conflict"))

    add("t37_log_file_missing", None, unknown("log_unreadable"))

    rows = three_calls()
    rows[1]["message"]["usage"]["server_tool_use"]["web_search_requests"] = "0"
    add("t38_tool_count_not_a_count", dump(rows), unknown("bad_counter"))

    a = three_calls()[:4]          # calls 1 and 2
    b = three_calls((1, 2, 1))[2:]  # call 2 again, and call 3
    files["t39_part_b.jsonl"] = dump(b)
    add("t39_same_call_in_two_files", dump(a), unknown("request_link_conflict"),
        extra_logs=["t39_part_b.jsonl"])

    files = {k: v for k, v in files.items() if v is not None}
    return files, exp


def main(argv):
    files, exp = build()
    blobs = {name: text.encode("utf-8") for name, text in files.items()}
    exp_blob = (json.dumps({"schema": "wd.study.w1.claude_meter_fixture_expectations.v1",
                            "marker": MARKER, "expect_cli_version": VER, "fixtures": exp},
                           indent=1, sort_keys=True) + "\n").encode("utf-8")
    if "--check" in argv:
        bad = []
        for name, blob in sorted(blobs.items()):
            p = os.path.join(FIX, name)
            if not os.path.isfile(p) or open(p, "rb").read() != blob:
                bad.append(name)
        p = os.path.join(HERE, "expected.json")
        if not os.path.isfile(p) or open(p, "rb").read() != exp_blob:
            bad.append("expected.json")
        on_disk = sorted(n for n in os.listdir(FIX)) if os.path.isdir(FIX) else []
        extra = [n for n in on_disk if n not in blobs]
        print("fixtures %d, differing %d, extra on disk %d" % (len(blobs), len(bad), len(extra)))
        for n in bad + extra:
            print("  " + n)
        return 1 if bad or extra else 0
    os.makedirs(FIX, exist_ok=True)
    for name, blob in sorted(blobs.items()):
        with open(os.path.join(FIX, name), "wb") as f:
            f.write(blob)
    with open(os.path.join(HERE, "expected.json"), "wb") as f:
        f.write(exp_blob)
    h = hashlib.sha256()
    for name in sorted(blobs):
        h.update(name.encode() + b"\0" + hashlib.sha256(blobs[name]).digest())
    print("wrote %d fixture files and expected.json; set digest %s" % (len(blobs), h.hexdigest()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
