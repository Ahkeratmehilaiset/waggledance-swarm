"""Grok usage adapter for one fresh session log.

Stdlib only. parse_grok(events) returns input_tokens, output_tokens and
total_tokens, or None when the meter is unknown. None is never a zero fill.
prompt_tokens already include their cache subset, so cached_prompt_tokens
are not added. Output adds reasoning once. Total is input plus output.
A shrinking prompt is stale and unknown.
"""
import argparse
import hashlib
import json
import sys

DEFAULT_B_MAX_S = 600
EVENT = "shell.turn.inference_done"
ALLOWED = frozenset((
    "msg",
    "sid",
    "loop_index",
    "prompt_tokens",
    "cached_prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "model_elapsed_ms",
))


def _whole(value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(value)
    if value < 0:
        raise ValueError(value)
    return value


def events_from_text(text):
    rows = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if isinstance(obj, dict) and obj.get("msg") == EVENT:
            rows.append(obj)
    return rows


def _kept(events):
    if not isinstance(events, list) or not events:
        return None
    seen = {}
    kept = []
    for row in events:
        if not isinstance(row, dict) or set(row) != ALLOWED or row.get("msg") != EVENT:
            return None
        key = (row.get("sid"), row.get("loop_index"))
        if not isinstance(key[0], str) or not key[0]:
            return None
        if not isinstance(key[1], int) or isinstance(key[1], bool):
            return None
        try:
            signature = (
                _whole(row["prompt_tokens"]),
                _whole(row["cached_prompt_tokens"]),
                _whole(row["completion_tokens"]),
                _whole(row["reasoning_tokens"]),
                _whole(row["model_elapsed_ms"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if signature[1] > signature[0]:
            return None
        prior = seen.get(key)
        if prior is not None and prior != signature:
            return None
        if prior is None:
            seen[key] = signature
            kept.append(row)
    sids = {row.get("sid") for row in kept}
    if len(sids) != 1:
        return None
    return sorted(kept, key=lambda row: row["loop_index"])


def parse_grok(events):
    kept = _kept(events)
    if not kept:
        return None
    previous_prompt = None
    output = 0
    last_prompt = None
    for row in kept:
        prompt = row["prompt_tokens"]
        if previous_prompt is not None and prompt < previous_prompt:
            return None
        previous_prompt = prompt
        last_prompt = prompt
        output += row["completion_tokens"] + row["reasoning_tokens"]
    return {
        "input_tokens": last_prompt,
        "output_tokens": output,
        "total_tokens": last_prompt + output,
    }


def elapsed_ms(events):
    kept = _kept(events)
    if not kept:
        return None
    return sum(row["model_elapsed_ms"] for row in kept)


def over_cap(events, b_max_s=DEFAULT_B_MAX_S):
    elapsed = elapsed_ms(events)
    if elapsed is None:
        return None
    return elapsed > int(b_max_s) * 1000


def templates_sha256(path):
    data = open(path, "rb").read()
    return hashlib.sha256(data).hexdigest()


def main(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", required=True)
    parser.add_argument("--b-max", type=int, default=DEFAULT_B_MAX_S)
    parser.add_argument("--templates-file")
    args = parser.parse_args(argv)
    text = open(args.log, encoding="utf-8").read()
    events = events_from_text(text)
    usage = None if events is None else parse_grok(events)
    result = {
        "usage": usage,
        "over_cap": None if events is None else over_cap(events, b_max_s=args.b_max),
        "b_max_s": int(args.b_max),
    }
    if args.templates_file:
        result["templates_sha256"] = templates_sha256(args.templates_file)
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0 if usage is not None else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
