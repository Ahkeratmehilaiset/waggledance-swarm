"""Independent cross-check of the block runner's reducer (wd_study_runner.py) by fable-5.

Synthetic only: an invented public task and an invented worker function. No
provider, no account, no real log, no network, no source execution.

The headline comparison (four blind slots against one solo) passes through the
common reducer, so its rule decides part of the result. These tests state the
rule Lead adopted on 2026-12-27 at 12:56:56Z, as properties:

- a slot that failed, timed out, was invalid or handed in more than 6 traces
  adds nothing, and does not void the other slots;
- exact duplicates across slots are one trace; traces are ranked by how many
  slots handed them in; the first 6 are kept;
- with no trace: CLEAN if a valid slot said CLEAN, else NONE;
- one false alarm among four still overrides three CLEAN votes (a true cost of
  blind pooling, kept on purpose).

One effect remains by design and is pinned down here so the protocol prints it:
slots that witness the same fault with different inputs fill the 6 places with
repeats.

Against the runner A4E74CD8 (the rule before the decision) the tests marked
"adopted rule" fail; that is the expected state until the runner is updated.

The runner is looked for beside the bundle (integrated layout) or in a folder
given as the first argument; without it every test here is skipped.

Run:  python -I -B tests/fable-5/test_crosscheck_runner.py [folder]
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
_extra = [a for a in sys.argv[1:] if os.path.isdir(a)]
sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if not os.path.isdir(a)]
RUN_DIR = next((d for d in _extra + [ROOT] if os.path.isfile(os.path.join(d, "wd_study_runner.py"))), None)
runner = None
if RUN_DIR:
    sys.path.insert(0, RUN_DIR)
    import wd_study_runner as runner  # noqa: E402

sys.path.insert(0, HERE)
import w1_reference as ref  # noqa: E402

MODULES = ["m%d" % i for i in range(1, 8)]
TASK = {
    "schema": "wd.study.public_task.v1",
    "task_id": "synthetic-task-1",
    "regime": "W",
    "spec": "synthetic",
    "modules": [{"module_id": m, "source": "synthetic source of " + m} for m in MODULES],
}
ORDER = ["A1", "A2", "A3", "A4"]


def trace(module, slot):
    # Each slot witnesses the same faulty module with its own input.
    return {"module_id": module, "inputs": [slot + 1, None, 7], "expected": slot}


@unittest.skipIf(runner is None, "wd_study_runner.py is not beside this bundle")
class Reducer(unittest.TestCase):
    def run_block(self, worker):
        with tempfile.TemporaryDirectory() as tmp:
            return runner.run_block(TASK, os.path.join(tmp, "block"), worker, best="claude",
                                    quota_ok=True, order=ORDER, retries=0)

    @staticmethod
    def ok(traces):
        return {"elapsed_ms": 10, "meter": "ok", "status": "ok",
                "verdict": "FAULTS" if traces else "NONE", "traces": traces, "covered": []}

    CLEAN = {"elapsed_ms": 10, "meter": "ok", "status": "ok", "verdict": "CLEAN", "traces": [], "covered": []}

    def test_adopted_rule_repeated_witnesses_no_longer_void_the_arm(self):
        """Three planted faults in m1..m3. Every slot finds all three, each with its own input."""
        handed_in = [trace(m, slot) for slot in range(4) for m in ("m1", "m2", "m3")]

        def worker(_task, job):
            return self.ok([trace(m, job["slot"]) for m in ("m1", "m2", "m3")])
        got = self.run_block(worker)
        solo = got["A1"]["submission"]
        self.assertEqual((solo["verdict"], len(solo["traces"])), ("FAULTS", 3))
        for arm in ("A2", "A3"):
            pool = got[arm]["submission"]
            self.assertEqual((pool["verdict"], len(pool["traces"])), ("FAULTS", 6), arm)
            for t in pool["traces"]:
                self.assertIn(t, handed_in)
            self.assertEqual(len({repr(sorted(t.items(), key=str)) for t in pool["traces"]}), 6)
            # What remains: the six places hold repeats. Each module is one fault here, so the
            # hits are the distinct modules among the six: 2 or 3, never a full score.
            hits = len({t["module_id"] for t in pool["traces"]})
            self.assertIn(hits, (2, 3))
            score = ref.m1(hits, 6, 3, "FAULTS")
            self.assertIn(score, (ref.Fraction(4, 9), ref.Fraction(2, 3)))
            self.assertLess(score, ref.m1(3, 3, 3, solo["verdict"]))

    def test_adopted_rule_a_trace_from_more_slots_is_kept_first(self):
        common = {"module_id": "m1", "inputs": [9, 9, 9], "expected": 27}

        def worker(_task, job):
            return self.ok([common, trace("m2", job["slot"]), trace("m3", job["slot"])])
        got = self.run_block(worker)
        pool = got["A3"]["submission"]            # 1 common + 8 own = 9 distinct traces
        self.assertEqual((pool["verdict"], len(pool["traces"])), ("FAULTS", 6))
        self.assertIn(common, pool["traces"])

    def test_adopted_rule_one_crashed_slot_adds_nothing_and_voids_nothing(self):
        def worker(_task, job):
            if job["arm"] == "A3" and job["slot"] == 3:
                return {"elapsed_ms": 10, "meter": "ok", "status": "crash"}
            return self.ok([trace("m1", 0)])
        got = self.run_block(worker)
        for arm in ORDER:
            sub = got[arm]["submission"]
            self.assertEqual((sub["verdict"], sub["traces"]), ("FAULTS", [trace("m1", 0)]), arm)

    def test_adopted_rule_a_slot_with_more_than_six_traces_adds_nothing(self):
        flood = [trace("m%d" % (i % 7 + 1), 40 + i) for i in range(7)]

        def worker(_task, job):
            if job["arm"] == "A3" and job["slot"] == 2:
                return self.ok(flood)
            return self.ok([trace("m1", 0)])
        got = self.run_block(worker)
        sub = got["A3"]["submission"]
        self.assertEqual((sub["verdict"], sub["traces"]), ("FAULTS", [trace("m1", 0)]))

    def test_every_slot_failed_is_none(self):
        def worker(_task, job):
            return {"elapsed_ms": 10, "meter": "ok", "status": "crash"}
        got = self.run_block(worker)
        for arm in ORDER:
            self.assertEqual((got[arm]["submission"]["verdict"], got[arm]["submission"]["traces"]),
                             ("NONE", []), arm)

    def test_no_trace_and_one_clean_vote_is_clean(self):
        def worker(_task, job):
            if job["slot"] == 0:
                return dict(self.CLEAN)
            return self.ok([])
        got = self.run_block(worker)
        for arm in ORDER:
            self.assertEqual(got[arm]["submission"]["verdict"], "CLEAN", arm)

    def test_no_trace_and_no_clean_vote_is_none(self):
        def worker(_task, job):
            return self.ok([])
        got = self.run_block(worker)
        for arm in ORDER:
            self.assertEqual(got[arm]["submission"]["verdict"], "NONE", arm)

    def test_one_false_alarm_among_four_overrides_three_clean_votes(self):
        def worker(_task, job):
            if job["arm"] == "A3" and job["slot"] == 1:
                return self.ok([trace("m5", 1)])
            return dict(self.CLEAN)
        got = self.run_block(worker)
        self.assertEqual(got["A1"]["submission"]["verdict"], "CLEAN")
        self.assertEqual(got["A3"]["submission"]["verdict"], "FAULTS")
        # On a clean control: solo scores 1, the pool scores 0. Kept on purpose.
        self.assertEqual(ref.m1(0, 0, 0, "CLEAN"), 1)
        self.assertEqual(ref.m1(0, 1, 0, "FAULTS"), 0)

    def test_time_charged_never_exceeds_the_cap(self):
        def worker(_task, job):
            return {"elapsed_ms": job["remaining_ms"] + 5, "meter": "ok", "status": "ok",
                    "verdict": "CLEAN", "traces": [], "covered": []}
        got = self.run_block(worker)
        for arm in ORDER:
            self.assertLessEqual(got[arm]["charged_ms"], 600000, arm)
            self.assertEqual(got[arm]["submission"]["verdict"], "NONE", arm)  # every slot timed out


if __name__ == "__main__":
    unittest.main(verbosity=1)
