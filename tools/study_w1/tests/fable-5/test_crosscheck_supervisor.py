"""Independent cross-check of the supervisor (wd_study_meter.py) by fable-5.

Synthetic only: an invented clock, invented sessions, the synthetic Claude log
fixtures of this folder. No account, no CLI, no real log, no network.

The supervisor is looked for beside the bundle (integrated layout) or in the
folder named by the environment variable W1_SUPERVISOR_DIR; without it every
test here is skipped.

Each test states a property the study plan needs. Tests named
"test_documents_..." do not judge: they pin down behaviour that the protocol
and the run sheet must describe truthfully.

Run:  python -I -B tests/fable-5/test_crosscheck_supervisor.py
(with -I the variable is ignored; pass the folder as the first argument instead)
"""
import functools
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
FIX = os.path.join(HERE, "fixtures")

_extra = [a for a in sys.argv[1:] if os.path.isdir(a)]
sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if not os.path.isdir(a)]
_candidates = _extra + [ROOT, os.environ.get("W1_SUPERVISOR_DIR", "")]
SUP_DIR = next((d for d in _candidates if d and os.path.isfile(os.path.join(d, "wd_study_meter.py"))), None)
sys.path.insert(0, ROOT)
import wd_meter_claude as claude  # noqa: E402

sup = None
if SUP_DIR:
    sys.path.insert(0, SUP_DIR)
    import wd_study_meter as sup  # noqa: E402

VER = "9.9.1"
MODEL = "synthetic-model-x1"
ROW_KEYS = {"schema", "task_id", "arm", "slot", "pass_index", "attempt", "session_id",
            "vendor", "model", "elapsed_ms", "reserved_tokens", "status", "reason", "usage"}


def events(name):
    return claude.load_claude_events([os.path.join(FIX, name + ".jsonl")])


def row_is_schema_shaped(row):
    """meter_row v1, restated by hand."""
    if set(row) != ROW_KEYS or row["schema"] != "wd.study.meter_row.v1":
        return False
    if row["status"] == "ok":
        u = row["usage"]
        return (isinstance(u, dict) and {"input_tokens", "output_tokens", "total_tokens"} <= set(u)
                and all(type(u[k]) is int and u[k] >= 0 for k in ("input_tokens", "output_tokens", "total_tokens")))
    return row["status"] == "unknown" and row["usage"] is None and bool(row["reason"])


@unittest.skipIf(sup is None, "wd_study_meter.py is not beside this bundle")
class Supervisor(unittest.TestCase):
    def setUp(self):
        self.now = 0
        parse = functools.partial(claude.parse_claude, expect_cli_version=VER, expect_model=MODEL)
        self.s = sup.Supervisor(10 ** 6, {"claude": (MODEL, VER), "codex": ("m", "v")},
                                adapters={"claude": parse}, clock=lambda: self.now)
        self.args = dict(task_id="t1", arm="A3", slot=0, pass_index=0, attempt=0,
                         session_id="s1", vendor="claude", model=MODEL, version=VER,
                         account="acct-claude", exclusive=True, worst_case=100000)

    # ---- the Claude adapter through the supervisor ----------------------
    def test_claude_adapter_reconciles_to_an_ok_row(self):
        ev = events("t02_repeated_rows_per_message_id")
        total = claude.parse_claude(ev, VER)["total_tokens"]
        self.s.begin(**self.args)
        self.now = 1000
        row = self.s.finish("s1", ev, total)
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["usage"]["total_tokens"], total)
        self.assertTrue(row_is_schema_shaped(row), row)
        self.assertEqual(self.s.total(), total)

    def test_naive_row_sum_would_not_reconcile(self):
        # The account total equals the once-per-message sum; a per-row sum is larger.
        ev = events("t02_repeated_rows_per_message_id")
        naive = 0
        for r in ev:
            if r.get("type") == "assistant":
                u = r["message"]["usage"]
                naive += sum(u[k] for k in ("input_tokens", "cache_creation_input_tokens",
                                            "cache_read_input_tokens", "output_tokens"))
        self.s.begin(**self.args)
        row = self.s.finish("s1", ev, naive)
        self.assertEqual(row["status"], "unknown")
        self.assertIsNone(row["usage"])

    def test_every_refused_fixture_gives_an_unknown_row_never_a_zero(self):
        with open(os.path.join(HERE, "expected.json"), encoding="utf-8") as f:
            expected = json.load(f)["fixtures"]
        for name, exp in sorted(expected.items()):
            if exp["status"] != "unknown" or len(exp["logs"]) != 1 or name == "t37_log_file_missing":
                continue
            ev = events(name)
            if ev is None:
                ev = []  # the loader refused the file; the supervisor then sees no events
            self.setUp()
            self.s.begin(**self.args)
            row = self.s.finish("s1", ev, 12345)
            self.assertEqual(row["status"], "unknown", name)
            self.assertIsNone(row["usage"], name)
            self.assertTrue(row_is_schema_shaped(row), name)
            self.assertIsNone(self.s.total(), name)

    def test_account_total_off_by_one_is_unknown(self):
        ev = events("t01_normal_one_row_per_call")
        total = claude.parse_claude(ev, VER)["total_tokens"]
        for delta in (total - 1, total + 1, None, True, float(total), str(total), -1):
            self.setUp()
            self.s.begin(**self.args)
            row = self.s.finish("s1", ev, delta)
            self.assertEqual(row["status"], "unknown", repr(delta))
            self.assertIsNone(row["usage"])

    def test_adapter_answers_outside_the_form_are_unknown(self):
        for answer in ({"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "bonus": 1},
                       {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                       {"input_tokens": 1, "output_tokens": 1, "total_tokens": 3},
                       {"input_tokens": True, "output_tokens": 1, "total_tokens": 2},
                       {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "reasoning_tokens": 2},
                       {"input_tokens": 1, "output_tokens": 1}, None, 5, "x"):
            s = sup.Supervisor(100, {"claude": (MODEL, VER)}, adapters={"claude": lambda e, a=answer: a},
                               clock=lambda: 0)
            s.begin(**dict(self.args, worst_case=10))
            row = s.finish("s1", [], 2)
            self.assertEqual(row["status"], "unknown", repr(answer))
            self.assertIsNone(row["usage"])

    def test_adapter_that_raises_is_unknown(self):
        def boom(_events):
            raise RuntimeError("synthetic")
        s = sup.Supervisor(100, {"claude": (MODEL, VER)}, adapters={"claude": boom}, clock=lambda: 0)
        s.begin(**dict(self.args, worst_case=10))
        row = s.finish("s1", [], 2)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("adapter_error", row["reason"])
        self.assertTrue(row_is_schema_shaped(row))

    # ---- leases, pins and time ------------------------------------------
    def test_changed_model_or_cli_version_is_denied_before_dispatch(self):
        for change in (dict(model="other"), dict(version="9.9.2"), dict(vendor="grok"),
                       dict(exclusive=False), dict(session_id=""), dict(worst_case=0)):
            with self.assertRaises(ValueError, msg=repr(change)):
                self.s.begin(**dict(self.args, **change))

    def test_session_id_is_never_reused(self):
        ev = events("t01_normal_one_row_per_call")
        total = claude.parse_claude(ev, VER)["total_tokens"]
        self.s.begin(**self.args)
        self.s.finish("s1", ev, total)
        with self.assertRaises(ValueError):
            self.s.begin(**dict(self.args, attempt=1))

    def test_slices_follow_the_protocol_formula(self):
        b = 600000
        self.assertEqual(sup.slice_ms("A1", b), b)
        self.assertEqual(sup.slice_ms("A2", b), b // 4)
        self.assertEqual(sup.slice_ms("A3", b), b // 4)
        for handoff, reducer in ((0, 0), (1000, 2000), (7, 11)):
            self.assertEqual(sup.slice_ms("A4", b, handoff, reducer), (b - handoff - reducer) // 8)
            # Four slots, two passes, plus the charged overhead never exceed B.
            self.assertLessEqual(4 * 2 * sup.slice_ms("A4", b, handoff, reducer) + handoff + reducer, b)
        for arm in ("A1", "A2", "A3"):
            with self.assertRaises(ValueError):
                sup.slice_ms(arm, b, 1000, 0)

    def test_budget_above_600_seconds_is_refused(self):
        with self.assertRaises(ValueError):
            sup.slice_ms("A1", 600001)

    def test_retry_in_one_slot_keeps_the_first_deadline(self):
        ev = events("t01_normal_one_row_per_call")
        first = self.s.begin(**self.args)
        self.now = 100000
        self.s.finish("s1", ev, claude.parse_claude(ev, VER)["total_tokens"])
        again = self.s.begin(**dict(self.args, attempt=1, session_id="s2"))
        self.assertEqual(first, again)
        self.assertEqual(first, 150000)

    def test_no_new_attempt_after_the_slot_deadline(self):
        ev = events("t01_normal_one_row_per_call")
        self.s.begin(**self.args)
        self.now = 150000
        self.s.finish("s1", ev, claude.parse_claude(ev, VER)["total_tokens"])
        with self.assertRaises(ValueError):
            self.s.begin(**dict(self.args, attempt=1, session_id="s2"))

    def test_reservation_is_returned_exactly(self):
        ev = events("t01_normal_one_row_per_call")
        total = claude.parse_claude(ev, VER)["total_tokens"]
        before = self.s.remaining
        self.s.begin(**self.args)
        self.assertEqual(self.s.remaining, before - 100000)
        self.s.finish("s1", ev, total)
        self.assertEqual(self.s.remaining, before - total)

    # ---- behaviour the protocol and run sheet must describe --------------
    def test_documents_one_unknown_row_blocks_every_later_dispatch(self):
        self.s.begin(**self.args)
        row = self.s.finish("s1", [], None)
        self.assertEqual(row["status"], "unknown")
        with self.assertRaises(ValueError):
            self.s.begin(**dict(self.args, task_id="t2", session_id="s2"))
        self.assertIsNone(self.s.total())

    def test_documents_two_live_sessions_on_one_account_are_denied(self):
        # Arm A2 uses one vendor four times: with one account the four slots cannot overlap.
        self.s.begin(**dict(self.args, arm="A2", slot=0, session_id="a"))
        with self.assertRaises(ValueError):
            self.s.begin(**dict(self.args, arm="A2", slot=1, session_id="b"))
        self.s.begin(**dict(self.args, arm="A2", slot=1, session_id="c", account="acct-claude-2"))

    def test_documents_a_call_cut_at_the_deadline_is_an_unknown_meter(self):
        # A session ended at the deadline while a call was in flight leaves a
        # request-start row without a usage row: the Claude adapter cannot count it.
        ev = events("t11_call_started_without_usage_row")
        self.s.begin(**self.args)
        self.now = 150000
        killed = []
        self.s.expire(killed.append)
        self.assertEqual(killed, ["s1"])
        row = self.s.finish("s1", ev, 99999)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("cutoff", row["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
