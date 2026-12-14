"""Read verifier verdicts from original payloads without rewriting legacy rows."""

import json


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("ambiguous JSON object")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("invalid JSON constant")


def stored_pass(data: str, *, case: bool = False) -> int:
    """SQLite scalar for unambiguous literal passes, including legacy rows."""
    try:
        record = json.loads(data, object_pairs_hook=_unique_object,
                            parse_constant=_reject_constant)
    except (ValueError, TypeError, RecursionError):
        return 0
    if case and isinstance(record, dict):
        record = record.get("verifier_result")
    return int(isinstance(record, dict) and record.get("passed") is True)
