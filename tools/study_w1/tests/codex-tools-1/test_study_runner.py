"""Synthetic Stage 0 cases. No participants or provider calls."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import wd_study_runner as r


TRACE = dict(module_id="0", inputs=[2], expected=3)
TASK = dict(schema="wd.study.public_task.v1", task_id="x", regime="L", spec="increment",
            modules=[dict(module_id=str(i), source="plus one") for i in range(5)],
            public_examples=[TRACE])


def attempt(verdict="CLEAN", traces=None, **kw):
    return dict(dict(elapsed_ms=10, status="ok", meter="ok", verdict=verdict,
                     traces=traces or [], covered=[]), **kw)


class Runner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "block"
        self.calls = []

    def block(self, fn=lambda job: attempt(), **kw):
        def worker(public, job):
            self.calls.append(job)
            return fn(job)
        return r.run_block(TASK, self.path, worker, best="claude", quota_ok=True,
                           order=["A1","A2","A3","A4"], **kw)

    def test_arm_counts_and_deadline(self):
        def worker(job):
            return [attempt(elapsed_ms=job["remaining_ms"]), attempt(status="crash"),
                    attempt("FAULTS", [TRACE]*7), attempt()][job["slot"]]
        result = self.block(worker)
        for arm, expected in zip(r.ARMS, ((0,1,0), (1,1,1), (1,1,1), (2,2,2))):
            row = json.loads((self.path / (arm + "-result.json")).read_bytes())
            self.assertEqual(row, result[arm])
            self.assertEqual((row["crash_count"], row["timeout_count"], row["over_limit_count"]), expected)
        self.assertEqual(result["A1"]["submission"]["verdict"], "NONE")

    def test_schedule(self):
        result = self.block(reducer_ms=1001, handoff_ms=1000, overhead_ms=100)
        self.assertEqual(len(self.calls), 17)
        self.assertEqual([j["vendor"] for j in self.calls[:5]], ["claude"]*5)
        self.assertEqual(len({j["vendor"] for j in self.calls[5:9]}), 4)
        self.assertTrue(all(j["handoff"] is None for j in self.calls[:13]))
        self.assertEqual(self.calls[-1]["remaining_ms"], (600000-2101)//8)
        for arm, row in result.items():
            self.assertEqual(row["submission"]["verdict"], "CLEAN")
            self.assertEqual(row["charged_ms"], 1101 + (1000 if arm=="A4" else 0)
                             + 10*sum(j["arm"]==arm for j in self.calls))
        self.assertEqual(json.loads((self.path/"complete.json").read_bytes()), result)

    def test_handoff(self):
        def worker(job):
            return attempt("FAULTS", [TRACE], covered=["0"])
        self.block(worker, replay=lambda task, trace: 2)
        self.assertEqual(self.calls[-1]["handoff"], {"coverage":[1,0,0,0,0],"traces":[TRACE]})
        self.assertIsNone(self.calls[12]["handoff"])

    def test_unreproduced(self):
        self.block(lambda j: attempt("FAULTS", [TRACE]), replay=lambda t,x: 3)
        self.assertEqual(self.calls[-1]["handoff"]["traces"], [])

    def test_retry(self):
        result = self.block(lambda j: attempt(status="retry" if not j["attempt"] else "ok"))
        self.assertEqual(self.calls[1]["remaining_ms"], self.calls[0]["remaining_ms"]-10)
        self.assertEqual(result["A1"]["submission"]["verdict"], "CLEAN")

    def test_overrun(self):
        result = self.block(lambda j: attempt(elapsed_ms=j["remaining_ms"]+1))
        self.assertEqual(result["A1"]["submission"]["verdict"], "NONE")
        self.assertLessEqual(result["A1"]["charged_ms"], 600000)

    def test_unknown_crash(self):
        def crash(job):
            raise RuntimeError("no text in journal")
        result = self.block(crash)
        self.assertEqual(result["A1"]["meter"], "unknown")
        self.assertEqual(result["A1"]["submission"]["verdict"], "NONE")
        self.assertNotIn("no text", str(result))

    def test_no_false_clean(self):
        for value in (attempt("NONE"), attempt("FAULTS", [TRACE]*7),
                      attempt("CLEAN", [TRACE]), attempt(status="crash"),
                      attempt("FAULTS", [dict(TRACE, note="secret")])):
            root = self.path
            self.path = root.parent / str(len(self.calls))
            self.assertEqual(self.block(lambda j: value)["A1"]["submission"]["verdict"], "NONE")

    def test_preflight(self):
        for bad in (dict(TASK, extra=1), dict(TASK, modules=TASK["modules"][:4]),
                    dict(TASK, public_examples=[dict(TRACE, inputs=[True])])):
            with self.assertRaises(ValueError):
                r.run_block(bad, self.path, None, best="codex", quota_ok=True)
        with self.assertRaises(ValueError):
            self.block(budget_ms=600001)
        with self.assertRaises(ValueError):
            r.run_block(TASK, self.path, None, best="codex", quota_ok=False)
        self.assertFalse(self.path.exists())

    def test_interrupt_no_repeat(self):
        def interrupt(job):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.block(interrupt)
        self.assertFalse((self.path/"complete.json").exists())
        self.assertTrue(list(self.path.glob("*start*.json")))
        with self.assertRaises(FileExistsError):
            self.block()
        self.assertEqual(len(self.calls), 1)

    def test_untrusted_discrepancy_not_in_examples(self):
        false = dict(TRACE, expected=9)
        self.block(lambda j: attempt("FAULTS", [false], covered=["4"]), replay=lambda t,x: 3)
        self.assertEqual(self.calls[-1]["handoff"], dict(traces=[false], coverage=[1,0,0,0,0]))

    def test_job_isolation(self):
        def mutate(job):
            if job["handoff"] is not None:
                self.assertEqual(job["handoff"]["coverage"], [0]*5)
                job["handoff"]["coverage"][0] = 1
            return attempt()
        self.assertEqual(self.block(mutate)["A4"]["submission"]["verdict"], "CLEAN")

    def test_retry_unknown_is_sticky(self):
        result = self.block(lambda j: attempt() if j["attempt"] else
                            attempt(status="retry", meter="unknown"))
        self.assertEqual(list(result), ["A1"])
        self.assertEqual(result["A1"]["meter"], "unknown")
        self.assertEqual(len(self.calls), 1)
        self.assertFalse((self.path / "complete.json").exists())

    def test_pooled_overflow(self):
        result = self.block(lambda j: attempt("FAULTS",
            [dict(TRACE, inputs=[j["slot"], i]) for i in reversed(range(2))]))
        expected = [dict(TRACE, inputs=[slot, i]) for slot in range(3) for i in range(2)]
        for arm in ("A2", "A3", "A4"):
            self.assertEqual(result[arm]["submission"]["traces"], expected)
            self.assertEqual(result[arm]["pool"]["truncated"], 2)
        self.assertEqual(len(result["A1"]["submission"]["traces"]), 2)

    def test_support_across_passes_and_nullable_ties(self):
        repeated = dict(TRACE, inputs=[None])
        winner = dict(TRACE, inputs=[9])
        other = dict(TRACE, inputs=[10])
        def worker(job):
            if job["slot"] == 0:
                return attempt("FAULTS", [repeated]*6)
            if job["pass_index"]:
                return attempt("NONE")
            return attempt("FAULTS", [winner if job["slot"] < 3 else other])
        row = self.block(worker)["A4"]
        self.assertEqual(row["submission"]["traces"], [winner, other, repeated])
        self.assertEqual(row["pool"]["support"], [2, 1, 1])
        self.assertEqual(row["pool"]["redundant"], 12)
        self.assertEqual(row["pool"]["excluded_slots"], [])

    def test_partial_failure_charged(self):
        def worker(job):
            return [attempt(status="crash"), attempt(status="timeout"),
                    attempt("FAULTS", [TRACE]*7), attempt("FAULTS", [TRACE])][job["slot"]]
        result = self.block(worker)
        self.assertEqual(result["A1"]["submission"]["verdict"], "NONE")
        for arm in ("A2", "A3", "A4"):
            row = result[arm]
            self.assertEqual(row["meter"], "ok")
            self.assertEqual(row["charged_ms"], 83 if arm == "A4" else 42)
            self.assertEqual(row["submission"]["traces"], [TRACE])
            self.assertEqual(row["pool"]["excluded_slots"], [0, 1, 2])

    def test_clean_requires_valid_vote(self):
        def worker(job):
            if job["slot"] == 0:
                return attempt("CLEAN", [TRACE])
            if job["slot"] == 1 and job["arm"] != "A2":
                return attempt()
            if job["slot"] == 2 and job["arm"] == "A3":
                return attempt("FAULTS", [TRACE])
            return attempt("NONE")
        result = self.block(worker)
        self.assertEqual([result[a]["submission"]["verdict"] for a in r.ARMS],
                         ["NONE", "NONE", "FAULTS", "CLEAN"])

    def test_support_beats_lexical_cut(self):
        winner = dict(TRACE, inputs=[99])
        def worker(job):
            if job["slot"] == 0:
                return attempt("FAULTS", [dict(TRACE, inputs=[i]) for i in range(6)])
            return attempt("FAULTS", [winner])
        row = self.block(worker)["A3"]
        self.assertEqual(row["submission"]["traces"][0], winner)
        self.assertEqual(row["pool"]["support"], [3, 1, 1, 1, 1, 1])

    def test_unknown_stops_mid_arm(self):
        def worker(job):
            return attempt(meter="unknown" if job["arm"] == "A2" and job["slot"] == 1 else "ok")
        result = self.block(worker)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(result["A2"]["charged_ms"], 22)
        self.assertEqual(result["A2"]["submission"]["verdict"], "NONE")
        self.assertEqual(result["A2"]["meter"], "unknown")
        for arm in ("A1", "A2"):
            self.assertEqual(json.loads((self.path / (arm+"-result.json")).read_bytes()), result[arm])
        self.assertFalse((self.path / "complete.json").exists())

    def test_interruption_preserves_completed_arms(self):
        def worker(job):
            if job["arm"] == "A3":
                raise KeyboardInterrupt
            return attempt()
        with self.assertRaises(KeyboardInterrupt):
            self.block(worker)
        for arm in ("A1","A2"):
            row = json.loads((self.path / (arm+"-result.json")).read_bytes())
            self.assertEqual(row["submission"]["verdict"], "CLEAN")
        self.assertFalse((self.path / "A3-result.json").exists())
        self.assertFalse((self.path / "complete.json").exists())

    def test_no_self_reported_coverage(self):
        self.block(lambda j: attempt(covered=["0","1"]))
        self.assertEqual(self.calls[-1]["handoff"]["coverage"], [0]*5)

    def test_missing_replay_is_explicit_and_never_study_ready(self):
        with self.assertRaises(ValueError):
            self.block(study=True)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.calls)
        result = self.block()
        self.assertEqual(result["A4"]["replay_status"], "missing")
        meta = json.loads((self.path / "block.json").read_bytes())
        self.assertFalse(meta["study"])
        self.assertFalse(meta["replay_supplied"])

    def test_unencodable_worker_integer_cannot_abort_block(self):
        if not sys.get_int_max_str_digits():
            self.skipTest("interpreter digit limit disabled")
        huge = 10 ** sys.get_int_max_str_digits()
        def worker(job):
            return attempt("FAULTS", [TRACE, dict(TRACE, expected=huge)] if job["slot"] == 0 else [TRACE])
        result = self.block(worker, replay=lambda task, trace: 2)
        self.assertEqual(result["A1"]["submission"]["verdict"], "NONE")
        self.assertEqual(result["A4"]["submission"]["traces"], [TRACE])
        self.assertEqual(len(self.calls), 17)
