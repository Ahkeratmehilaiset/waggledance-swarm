"""Fail-closed Antigravity (agy / Gemini) local transcript token meter for Study-W1.

Pure Python 3 standard library only (zero repository imports).
Parses `<appDataDir>/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`
metadata-only, accounting for both `PLANNER_RESPONSE` model turns and `CHECKPOINT`
context-compaction summarization calls while never emitting prompt, thinking, or tool
content. Any missing, corrupt, non-DONE, zero-token, model-drifted, schema-drifted, or
non-fresh session fails closed to `None` / `status="unknown"` (`usage=None`, never 0).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any, Iterable, Mapping


KNOWN_STEP_TYPES = frozenset(
    {
        "USER_INPUT",
        "PLANNER_RESPONSE",
        "GENERIC",
        "SYSTEM_MESSAGE",
        "CHECKPOINT",
    }
)

INFERENCE_STEP_TYPES = frozenset({"PLANNER_RESPONSE", "CHECKPOINT"})

ALLOWED_PLANNER_KEYS = frozenset(
    {
        "step_index",
        "source",
        "type",
        "status",
        "created_at",
        "model",
        "input_tokens",
        "cache_read_tokens",
        "output_tokens",
        "thinking",
        "tool_calls",
        "content",
        "truncated_fields",
    }
)

ALLOWED_CHECKPOINT_KEYS = frozenset(
    {
        "step_index",
        "source",
        "type",
        "status",
        "created_at",
        "model",
        "input_tokens",
        "cache_read_tokens",
        "output_tokens",
        "content",
        "truncated_fields",
    }
)


def _is_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _parse_iso_utc(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _fail(error_code: str, detail: str) -> dict[str, Any]:
    return {
        "status": "unknown",
        "error_code": error_code,
        "reason": f"{error_code}: {detail}",
        "observed_model": None,
        "usage": None,
        "breakdown": None,
    }


def parse_gemini_detailed(
    events: Iterable[Any] | Path | str,
    *,
    expected_model: str | None = None,
    min_created_at_utc: str | None = None,
) -> dict[str, Any]:
    """Fail-closed detailed parser returning status='ok'|'unknown', usage, and breakdown."""
    min_dt: datetime | None = None
    if min_created_at_utc is not None:
        min_dt = _parse_iso_utc(min_created_at_utc)
        if min_dt is None:
            return _fail("invalid_min_created_at", "min_created_at_utc is not valid ISO-8601 UTC")

    raw_items: Iterable[Any]
    if isinstance(events, Path):
        if not events.is_file():
            return _fail("missing_transcript", "transcript file does not exist")
        try:
            text = events.read_text(encoding="utf-8")
        except OSError as exc:
            return _fail("unreadable_transcript", f"OS error reading transcript ({exc.__class__.__name__})")
        except UnicodeDecodeError:
            return _fail("malformed_jsonl", "invalid UTF-8 in transcript")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if not lines:
            return _fail("empty_transcript", "transcript contains zero non-empty lines")
        raw_items = lines
    elif isinstance(events, str):
        # Treat an existing path string as a file path only if single-line without JSON braces
        if "\n" not in events and not events.lstrip().startswith("{"):
            candidate = Path(events)
            if candidate.is_file():
                return parse_gemini_detailed(
                    candidate,
                    expected_model=expected_model,
                    min_created_at_utc=min_created_at_utc,
                )
            return _fail("missing_transcript", "transcript path string does not exist")
        lines = [ln for ln in events.splitlines() if ln.strip()]
        if not lines:
            return _fail("empty_transcript", "transcript string is empty")
        raw_items = lines
    else:
        raw_items = events

    seen_inference_steps: dict[int, tuple[str, str, str | None, int, int, int]] = {}
    observed_model: str | None = None
    uncached_input_sum = 0
    cached_input_sum = 0
    output_sum = 0
    planner_calls = 0
    checkpoint_calls = 0
    row_count = 0

    for idx, item in enumerate(raw_items):
        row_count += 1
        obj: Any
        if isinstance(item, (str, bytes, bytearray)):
            try:
                raw_line = item.decode("utf-8", errors="strict") if not isinstance(item, str) else item
            except UnicodeDecodeError:
                return _fail("malformed_jsonl", f"invalid UTF-8 bytes at row {idx}")
            if not raw_line.strip():
                continue
            try:
                obj = json.loads(raw_line)
            except (ValueError, UnicodeDecodeError):
                return _fail("malformed_jsonl", f"JSON parse error at row {idx}")
        elif isinstance(item, Mapping):
            obj = item
        else:
            return _fail("malformed_jsonl", f"non-object event at row {idx}")

        if not isinstance(obj, Mapping):
            return _fail("malformed_jsonl", f"JSON row {idx} is not an object")

        step_type = obj.get("type")
        if not isinstance(step_type, str) or step_type not in KNOWN_STEP_TYPES:
            return _fail("unknown_schema_field", f"unrecognized step type at row {idx}")

        if min_dt is not None:
            row_dt = _parse_iso_utc(obj.get("created_at"))
            if row_dt is None:
                return _fail("unknown_schema_field", f"missing or invalid created_at at row {idx}")
            if row_dt < min_dt:
                return _fail("session_not_fresh", f"row {idx} predates min_created_at_utc")

        if step_type not in INFERENCE_STEP_TYPES:
            # Guard: non-inference step must never carry hidden token fields
            for tok_key in ("input_tokens", "cache_read_tokens", "output_tokens"):
                if tok_key in obj:
                    return _fail("unknown_schema_field", f"unexpected token field on {step_type} row {idx}")
            continue

        allowed_keys = ALLOWED_PLANNER_KEYS if step_type == "PLANNER_RESPONSE" else ALLOWED_CHECKPOINT_KEYS
        unknown_keys = set(obj.keys()) - allowed_keys
        if unknown_keys:
            first_bad = sorted(unknown_keys)[0]
            return _fail("unknown_schema_field", f"unexpected key '{first_bad}' on {step_type} row {idx}")

        step_index = obj.get("step_index")
        if not _is_nonneg_int(step_index):
            return _fail("unknown_schema_field", f"invalid step_index at row {idx}")

        status = obj.get("status")
        if status != "DONE":
            return _fail("non_done_inference_status", f"{step_type} step {step_index} has status={status!r}")

        in_tok = obj.get("input_tokens")
        cache_tok = obj.get("cache_read_tokens")
        out_tok = obj.get("output_tokens")
        if not (_is_nonneg_int(in_tok) and _is_nonneg_int(cache_tok) and _is_nonneg_int(out_tok)):
            return _fail("unknown_schema_field", f"missing or non-int token fields at step {step_index}")

        if (in_tok + cache_tok) <= 0 or out_tok <= 0:
            return _fail("zero_or_invalid_token_count", f"zero prompt or output tokens on DONE step {step_index}")

        row_model = obj.get("model")
        if step_type == "PLANNER_RESPONSE":
            if not isinstance(row_model, str) or not row_model.strip():
                return _fail("model_drift", f"missing model string on PLANNER_RESPONSE step {step_index}")
            row_model = row_model.strip()
        else:
            # CHECKPOINT compaction rows omit `model` in Antigravity agy logs
            if row_model is not None:
                if not isinstance(row_model, str) or not row_model.strip():
                    return _fail("model_drift", f"invalid model field on CHECKPOINT step {step_index}")
                row_model = row_model.strip()

        if row_model is not None:
            if expected_model is not None and row_model != expected_model:
                return _fail("model_drift", f"observed model '{row_model}' != expected '{expected_model}'")
            if observed_model is None:
                observed_model = row_model
            elif row_model != observed_model:
                return _fail("model_drift", f"mid-run model switch '{observed_model}' -> '{row_model}'")

        sig = (step_type, status, row_model, in_tok, cache_tok, out_tok)
        if step_index in seen_inference_steps:
            if seen_inference_steps[step_index] != sig:
                return _fail(
                    "conflicting_duplicate_step_index",
                    f"conflicting token payload on duplicate step_index={step_index}",
                )
            continue

        seen_inference_steps[step_index] = sig
        uncached_input_sum += in_tok
        cached_input_sum += cache_tok
        output_sum += out_tok
        if step_type == "PLANNER_RESPONSE":
            planner_calls += 1
        else:
            checkpoint_calls += 1

    if row_count == 0:
        return _fail("empty_transcript", "zero events supplied")

    total_calls = planner_calls + checkpoint_calls
    if total_calls == 0 or planner_calls == 0 or observed_model is None:
        return _fail("no_inference_calls", "zero completed PLANNER_RESPONSE calls in transcript")

    # Total prompt tokens billed/processed across turns = uncached new input + prefix cache reads.
    prompt_input_total = uncached_input_sum + cached_input_sum
    total_tokens = prompt_input_total + output_sum

    return {
        "status": "ok",
        "error_code": None,
        "reason": (
            f"ok: calls={total_calls} (planner={planner_calls}, checkpoint={checkpoint_calls}) "
            f"uncached_input={uncached_input_sum} cache_read={cached_input_sum} output={output_sum}"
        ),
        "observed_model": observed_model,
        "usage": {
            "input_tokens": prompt_input_total,
            "output_tokens": output_sum,
            "total_tokens": total_tokens,
        },
        "breakdown": {
            "uncached_input_tokens": uncached_input_sum,
            "cached_input_tokens": cached_input_sum,
            "prompt_input_tokens": prompt_input_total,
            "output_tokens": output_sum,
            "total_tokens": total_tokens,
            "planner_calls": planner_calls,
            "checkpoint_calls": checkpoint_calls,
            "calls_count": total_calls,
        },
    }


def parse_gemini(
    events: Iterable[Any] | Path | str,
    *,
    expected_model: str | None = None,
    min_created_at_utc: str | None = None,
) -> dict[str, int] | None:
    """Shared supervisor adapter contract: returns {input_tokens, output_tokens, total_tokens} or None."""
    res = parse_gemini_detailed(
        events,
        expected_model=expected_model,
        min_created_at_utc=min_created_at_utc,
    )
    if res["status"] != "ok" or res["usage"] is None:
        return None
    return dict(res["usage"])


def build_gemini_meter_row(
    transcript_path: Path | str,
    *,
    task_id: str,
    arm: str,
    slot: int = 0,
    pass_index: int = 0,
    attempt: int = 0,
    session_id: str = "unknown-session",
    expected_model: str | None = None,
    min_created_at_utc: str | None = None,
    elapsed_ms: int = 0,
    reserved_tokens: int = 0,
    include_extended_usage: bool = False,
) -> dict[str, Any]:
    """Builds a schema-valid `wd.study.meter_row.v1` record from a Gemini transcript file."""
    detailed = parse_gemini_detailed(
        Path(transcript_path),
        expected_model=expected_model,
        min_created_at_utc=min_created_at_utc,
    )
    model_str = detailed["observed_model"] or expected_model or "unknown"
    usage_obj: dict[str, Any] | None = None
    if detailed["status"] == "ok" and detailed["usage"] is not None:
        usage_obj = dict(detailed["usage"])
        if include_extended_usage and detailed["breakdown"] is not None:
            usage_obj["cached_input_tokens"] = detailed["breakdown"]["cached_input_tokens"]
            usage_obj["call_count"] = detailed["breakdown"]["calls_count"]

    return {
        "schema": "wd.study.meter_row.v1",
        "task_id": task_id,
        "arm": arm,
        "slot": slot,
        "pass_index": pass_index,
        "attempt": attempt,
        "session_id": session_id,
        "vendor": "gemini",
        "model": model_str,
        "elapsed_ms": elapsed_ms,
        "reserved_tokens": reserved_tokens,
        "status": detailed["status"],
        "reason": detailed["reason"],
        "usage": usage_obj,
    }


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail-closed Study-W1 Gemini transcript token meter.")
    parser.add_argument("--transcript", required=True, help="Path to Antigravity transcript.jsonl")
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--arm", default="A1", choices=["A1", "A2", "A3", "A4"])
    parser.add_argument("--slot", type=int, default=0)
    parser.add_argument("--pass-index", type=int, default=0)
    parser.add_argument("--attempt", type=int, default=0)
    parser.add_argument("--session-id", default="gemini-session-0")
    parser.add_argument("--expected-model", default=None)
    parser.add_argument("--min-created-at-utc", default=None)
    parser.add_argument("--elapsed-ms", type=int, default=0)
    parser.add_argument("--reserved-tokens", type=int, default=0)
    parser.add_argument("--extended-usage", action="store_true")
    args = parser.parse_args(argv)

    row = build_gemini_meter_row(
        args.transcript,
        task_id=args.task_id,
        arm=args.arm,
        slot=args.slot,
        pass_index=args.pass_index,
        attempt=args.attempt,
        session_id=args.session_id,
        expected_model=args.expected_model,
        min_created_at_utc=args.min_created_at_utc,
        elapsed_ms=args.elapsed_ms,
        reserved_tokens=args.reserved_tokens,
        include_extended_usage=args.extended_usage,
    )
    sys.stdout.write(json.dumps(row, indent=2, sort_keys=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
