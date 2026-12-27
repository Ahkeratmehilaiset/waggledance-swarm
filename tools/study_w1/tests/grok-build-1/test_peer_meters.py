"""Read-only synthetic cross-check of the Gemini and Claude meters.

Does not edit peer files, does not import the repository, and does not
open an account or a network socket.
"""
import importlib.util
import json
import sys
import unittest
from pathlib import Path

GEMINI_ROOT = CLAUDE_ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class PeerMeters(unittest.TestCase):
    def test_gemini_synthetic_case_returns_a_closed_total(self):
        meter = load("wd_meter_gemini_peer", GEMINI_ROOT / "wd_meter_gemini.py")
        doc = json.loads((GEMINI_ROOT / "tests" / "gemini-build-1" / "fixtures" / "gemini_transcript_cases.json").read_text(encoding="utf-8"))
        case = next(item for item in doc["cases"] if item["case_id"] == "trap1_valid_multi_turn")
        got = meter.parse_gemini(
            case["lines"],
            expected_model=case["expected_model"],
            min_created_at_utc=case["min_created_at_utc"],
        )
        self.assertIsNotNone(got)
        self.assertEqual(set(got), {"input_tokens", "output_tokens", "total_tokens"})
        self.assertEqual(got["total_tokens"], got["input_tokens"] + got["output_tokens"])
        self.assertEqual(got["output_tokens"], case["expected_totals"]["output_tokens"])
        uncached = case["expected_totals"]["input_tokens"]
        cached = case["expected_totals"]["cache_read_tokens"]
        self.assertIn(got["input_tokens"], (uncached, uncached + cached))

    def test_claude_synthetic_log_counts_thinking_once_and_disagreement_is_unknown(self):
        meter = load("wd_meter_claude_peer", CLAUDE_ROOT / "wd_meter_claude.py")
        fixture = CLAUDE_ROOT / "tests" / "fable-5" / "fixtures"
        rows = [json.loads(line) for line in (fixture / "t01_normal_one_row_per_call.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        got = meter.parse_claude(
            rows,
            "9.9.1",
            "synthetic-model-x1",
            "00000000-0000-4000-8000-0000000000a1",
        )
        self.assertIsNotNone(got)
        self.assertEqual(got["output_tokens"], 400 + 90 + 1200)
        self.assertNotEqual(got["output_tokens"], 400 + 90 + 1200 + 150 + 800)
        self.assertEqual(got["total_tokens"], got["input_tokens"] + got["output_tokens"])
        disagree = [json.loads(line) for line in (fixture / "t15_repeated_rows_disagree.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertIsNone(meter.parse_claude(
            disagree,
            "9.9.1",
            "synthetic-model-x1",
            "00000000-0000-4000-8000-0000000000a1",
        ))


if __name__ == "__main__":
    unittest.main()
