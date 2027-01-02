"""Synthetic traps for the Grok meter. No live log and no network."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import wd_meter_grok as meter


def event(**fields):
    base = {
        "msg": "shell.turn.inference_done",
        "sid": "fresh-1",
        "loop_index": 0,
        "prompt_tokens": 100,
        "cached_prompt_tokens": 40,
        "completion_tokens": 10,
        "reasoning_tokens": 4,
        "model_elapsed_ms": 1000,
    }
    base.update(fields)
    return base


def text_of(*rows):
    return "\n".join(json.dumps(row) for row in rows)


class MeterTraps(unittest.TestCase):
    def test_empty_log_is_unknown_not_zero(self):
        self.assertEqual(meter.events_from_text(""), [])
        self.assertIsNone(meter.parse_grok([]))
        self.assertIsNone(meter.parse_grok(meter.events_from_text("")))

    def test_identical_duplicate_loop_is_counted_once(self):
        first = event(loop_index=1, completion_tokens=2, reasoning_tokens=1)
        later = event(loop_index=2, prompt_tokens=180, cached_prompt_tokens=20,
                      completion_tokens=5, reasoning_tokens=1)
        got = meter.parse_grok([first, dict(first), later])
        self.assertEqual(got["output_tokens"], 2 + 1 + 5 + 1)
        self.assertEqual(got["input_tokens"], 180)
        self.assertEqual(got["total_tokens"], 189)

    def test_conflicting_duplicate_loop_is_unknown_both_orders(self):
        first = event()
        other = event(completion_tokens=999)
        self.assertIsNone(meter.parse_grok([first, other]))
        self.assertIsNone(meter.parse_grok([other, first]))
        self.assertIsNone(meter.over_cap([first, other]))

    def test_cached_tokens_above_prompt_are_unknown(self):
        self.assertIsNone(meter.parse_grok([
            event(prompt_tokens=100, cached_prompt_tokens=101),
        ]))
        kept = meter.parse_grok([
            event(prompt_tokens=100, cached_prompt_tokens=100, completion_tokens=1, reasoning_tokens=0),
        ])
        self.assertEqual(kept["input_tokens"], 100)
        self.assertEqual(kept["output_tokens"], 1)

    def test_malformed_keys_are_unknown(self):
        extra = event()
        extra["note"] = "x"
        self.assertIsNone(meter.parse_grok([extra]))
        missing = event()
        del missing["reasoning_tokens"]
        self.assertIsNone(meter.parse_grok([missing]))
        self.assertIsNone(meter.parse_grok([event(loop_index=True)]))

    def test_prompt_tokens_are_not_summed_and_cache_is_not_added(self):
        rows = [
            event(loop_index=1, prompt_tokens=100, cached_prompt_tokens=40, completion_tokens=2, reasoning_tokens=1),
            event(loop_index=2, prompt_tokens=250, cached_prompt_tokens=100, completion_tokens=3, reasoning_tokens=1),
        ]
        got = meter.parse_grok(rows)
        self.assertEqual(got["input_tokens"], 250)
        self.assertNotEqual(got["input_tokens"], 100 + 250)
        self.assertNotEqual(got["input_tokens"], 250 + 100)
        self.assertEqual(got["output_tokens"], 2 + 1 + 3 + 1)
        self.assertEqual(got["total_tokens"], got["input_tokens"] + got["output_tokens"])

    def test_reasoning_is_included_once(self):
        got = meter.parse_grok([event(completion_tokens=8, reasoning_tokens=7)])
        self.assertEqual(got["output_tokens"], 15)
        self.assertNotEqual(got["output_tokens"], 8 + 7 + 7)
        self.assertEqual(got["total_tokens"], 100 + 15)

    def test_shrinking_prompt_is_unknown(self):
        rows = [
            event(loop_index=1, prompt_tokens=400, completion_tokens=9, reasoning_tokens=1),
            event(loop_index=2, prompt_tokens=50, completion_tokens=9, reasoning_tokens=1),
        ]
        self.assertIsNone(meter.parse_grok(rows))

    def test_over_cap_keeps_tokens(self):
        rows = [event(model_elapsed_ms=700_000, completion_tokens=6, reasoning_tokens=1)]
        got = meter.parse_grok(rows)
        self.assertEqual(got["output_tokens"], 7)
        self.assertTrue(meter.over_cap(rows, b_max_s=600))
        self.assertFalse(meter.over_cap(rows, b_max_s=800))

    def test_malformed_line_is_unknown(self):
        self.assertIsNone(meter.events_from_text("{not-json"))
        self.assertIsNone(meter.parse_grok([event(prompt_tokens="nope")]))

    def test_text_loader_feeds_parse_grok(self):
        raw = text_of(event(loop_index=1, completion_tokens=2, reasoning_tokens=0))
        loaded = meter.events_from_text(raw)
        self.assertEqual(meter.parse_grok(loaded)["output_tokens"], 2)


if __name__ == "__main__":
    unittest.main()
