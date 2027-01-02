"""Synthetic only. No account, CLI, real logs or network."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import wd_study_meter as m


def snapshot(k, last=1):
    def counts(i):
        return dict(input_tokens=7*i, cached_input_tokens=2*i,
                    output_tokens=3*i, reasoning_output_tokens=i, total_tokens=10*i)
    info = dict(total_token_usage=counts(k), last_token_usage=counts(last))
    return dict(type="event_msg", payload=dict(type="token_count", info=info))


class Traps(unittest.TestCase):
    def test_duplicates_and_subsets(self):
        self.assertEqual(m.parse_codex([snapshot(1), snapshot(1), snapshot(2)]),
                         dict(input_tokens=14, output_tokens=6, total_tokens=20))

    def test_gaps_reset_resume(self):
        for events in ([], [snapshot(2)], [snapshot(1), snapshot(3)],
                       [snapshot(1), snapshot(2), snapshot(1)], [snapshot(0, 0)],
                       [snapshot(1), {"type": "error"}], [None]):
            self.assertIsNone(m.parse_codex(events))

    def test_drift(self):
        for key, value in (("future", 0), ("total_tokens", 11), ("input_tokens", True),
                           ("cached_input_tokens", 8), ("reasoning_output_tokens", -1)):
            event = snapshot(1)
            event["payload"]["info"]["total_token_usage"][key] = value
            self.assertIsNone(m.parse_codex([event]))

    def setUp(self):
        self.now = 0
        self.s = m.Supervisor(20, {"codex": ("model", "v1")}, clock=lambda: self.now)
        self.args = dict(task_id="t", arm="A4", slot=0, pass_index=0, attempt=0,
                         session_id="s", vendor="codex", model="model", version="v1",
                         account="acct", exclusive=True, worst_case=12)

    def test_cap_lease_and_retry(self):
        begin = self.s.begin
        for changes in (dict(worst_case=21), dict(version="v2"), dict(exclusive=False),
                        dict(worst_case=None), dict(slot=4)):
            with self.assertRaises(ValueError):
                begin(**{**self.args, **changes})
        self.assertEqual(begin(**self.args), 75000)
        with self.assertRaises(ValueError):
            begin(**{**self.args, "session_id": "other", "slot": 1})
        self.now = 5000
        row = self.s.finish("s", [snapshot(1)], 10)
        self.assertEqual(row["status"], "ok")
        self.assertEqual(self.s.total(), 10)
        for changes in (dict(session_id="s2"), dict(attempt=1)):
            with self.assertRaises(ValueError):
                begin(**{**self.args, **changes, "worst_case": 10})
        self.args.update(session_id="s2", attempt=1, worst_case=10)
        self.assertEqual(begin(**self.args), 75000)
        self.assertEqual(self.s.finish("s2", [], None)["status"], "unknown")
        self.assertIsNone(self.s.total())

    def test_reconciliation_and_overrun(self):
        self.s.begin(**self.args)
        row = self.s.finish("s", [snapshot(1)], 11)
        self.assertIsNone(row["usage"])
        self.assertIsNone(self.s.total())

    def test_reservation_exceeded(self):
        self.s.begin(**self.args)
        row = self.s.finish("s", [snapshot(1), snapshot(2)], 20)
        self.assertIn("overrun", row["reason"])
        self.assertEqual(row["usage"]["total_tokens"], 20)
        with self.assertRaises(ValueError):
            self.s.begin(**{**self.args, "session_id": "new", "attempt": 1, "worst_case": 1})

    def test_cutoff(self):
        self.s.begin(**self.args)
        self.now = 75000
        killed = []
        self.s.expire(killed.append)
        self.assertEqual(killed, ["s"])
        self.assertIsNone(self.s.total())
        self.assertIn("cutoff", self.s.finish("s", [], None)["reason"])

    def test_arm(self):
        self.assertEqual(m.slice_ms("A4", 600000, 1000, 2000), 74625)
        self.assertEqual(m.slice_ms("A2", 600000, 0, 101), 149974)
        with self.assertRaises(ValueError):
            m.slice_ms("A1", 600001)

    def test_slow_parser_does_not_block_cutoff(self):
        import threading
        ready, release = threading.Event(), threading.Event()

        def slow(events):
            ready.set()
            release.wait(2)
            return m.parse_codex(events)

        self.s.parsers["codex"] = slow
        self.s.begin(**self.args)
        self.s.begin(**{**self.args, "session_id":"other", "slot":1,
                        "account":"second", "worst_case":8})
        thread = threading.Thread(target=self.s.finish, args=("s", [snapshot(1)], 10))
        thread.start()
        try:
            self.assertTrue(ready.wait(1))
            self.now = 75000
            killed = []
            self.s.expire(killed.append)
            self.assertTrue(thread.is_alive())
            self.assertEqual(killed, ["other"])
        finally:
            release.set()
            thread.join()

    def test_error_retry_stays_unknown(self):
        self.s.begin(**self.args)
        self.assertIsNone(self.s.finish("s", [], 0)["usage"])
        self.assertIsNone(self.s.total())
        with self.assertRaises(ValueError):
            self.s.begin(**{**self.args, "session_id":"retry", "attempt":1})

    def test_kill_failure(self):
        def fail(sid):
            raise OSError("trap")
        self.s.begin(**self.args)
        self.now = 75000
        with self.assertRaises(RuntimeError):
            self.s.expire(fail)
        self.s.finish("s", [snapshot(1)], 10)
        self.assertIsNone(self.s.total())

    def test_optional_usage(self):
        u = dict(input_tokens=7, output_tokens=3, total_tokens=10,
                 cached_input_tokens=5, cache_write_input_tokens=None,
                 reasoning_tokens=1, call_count=1)
        self.assertTrue(m.valid_usage(u))
        self.s.parsers["codex"] = lambda events: u
        self.s.begin(**self.args)
        row = self.s.finish("s", [], 10)
        self.assertEqual(set(row["usage"]), {"input_tokens", "output_tokens", "total_tokens"})
        for bad in (dict(reasoning_tokens=4), dict(call_count=True),
                    dict(extra=1), dict(cached_input_tokens=8)):
            self.assertFalse(m.valid_usage({**u, **bad}))

    def test_bundle(self):
        for name in ("public_task", "private_oracle", "meter_row", "submission", "template"):
            schema = json.loads((ROOT / "schemas" / (name+".schema.json")).read_bytes())
            self.assertFalse(schema["additionalProperties"])
            optional = {"public_examples"} if name == "public_task" else set()
            self.assertEqual(set(schema["properties"]) - set(schema["required"]), optional)
            if name == "submission":
                self.assertIn("NONE", schema["if"]["properties"]["verdict"]["enum"])
                self.assertEqual(schema["then"]["properties"]["traces"]["maxItems"], 0)
            if name == "private_oracle":
                keys = schema["properties"]["faults"]["items"]["required"]
                self.assertTrue({"target_module_id", "isolated_fault_source"} <= set(keys))
        data = json.loads((ROOT / "templates/codex-tools-1.json").read_bytes())
        self.assertEqual([(t["class_id"], t["author_family"]) for t in data["templates"]],
                         [("boundary", "codex"), ("aggregation", "codex")])

    def test_reconciliation_after_exit(self):
        self.s.begin(**self.args)
        self.now = 70000
        self.s.stop("s")
        self.now = 90000
        self.s.expire(self.fail)
        with self.assertRaises(ValueError):
            self.s.stop("s")
        row = self.s.finish("s", [snapshot(1)], 10)
        self.assertEqual((row["reason"], row["elapsed_ms"]), ("complete", 70000))

    def test_cutoff_latches_deadline(self):
        self.s.begin(**self.args)
        self.now = 76000
        self.s.expire(lambda sid: None)
        self.now = 90000
        row = self.s.finish("s", [snapshot(1)], 10)
        self.assertEqual((row["reason"], row["elapsed_ms"]), ("cutoff", 75000))
