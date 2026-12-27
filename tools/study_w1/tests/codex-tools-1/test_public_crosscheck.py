"""Offline integration checks. Defaults to the assembled study_w1 layout."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PEER = Path(os.environ.get("W1_ADAPTER_ROOT", ROOT))
RUNNER = Path(os.environ.get("W1_RUNNER_ROOT", ROOT))
BUNDLE = Path(os.environ.get("W1_TEMPLATE_BUNDLE", ROOT / "templates/combined-2b.json"))
DIGEST = "fabbcad5ac76d903ab67b8fc47bed3d43e45fb33df3d6da1ace2c4aa315df298"

# Separate fixture producer. Only the public projection crosses stdout.
PRODUCER = """
import json, random, runpy, sys
gen = runpy.run_path(sys.argv[1])
templates, digest = gen['load_templates_bundle'](sys.argv[2])
if digest != sys.argv[3]:
    raise ValueError('unexpected template digest')
for index, regime in enumerate(('W', 'L')):
    public = gen['_generate_single_task'](
        task_id='synthetic-' + regime, regime=regime, is_clean=False,
        templates=templates, operator_map={}, template_cursor=[0], rng=random.Random(137 + index))[0]
    print(json.dumps(public))
"""


class MeterCrossCheck(unittest.TestCase):
    def setUp(self):
        self.parse = runpy.run_path(str(PEER / "wd_meter_gemini.py"))["parse_gemini"]
        self.row = dict(type="PLANNER_RESPONSE", step_index=0, status="DONE",
                        model="fixture", input_tokens=2, cache_read_tokens=5, output_tokens=3)

    def test_bad_utf8(self):
        for bad in (bytes([255]), bytearray([0xc3]), b'{"type":"\xff"}'):
            with self.subTest(bad=bad):
                self.assertIsNone(self.parse([self.row, bad]))

    def test_conflict_both_orders(self):
        changed = dict(self.row, output_tokens=9)
        for pair in ([self.row, changed], [changed, self.row]):
            with self.subTest(pair=pair):
                self.assertIsNone(self.parse(pair))

    def test_duplicate_and_checkpoint(self):
        checkpoint = dict(self.row, step_index=1, type="CHECKPOINT")
        del checkpoint["model"]
        self.assertEqual(self.parse([self.row, checkpoint, self.row, checkpoint]),
                         dict(input_tokens=14, output_tokens=6, total_tokens=20))


class GeneratedPublic(unittest.TestCase):
    def test_generated_tasks(self):
        self.assertEqual(hashlib.sha256(BUNDLE.read_bytes()).hexdigest(), DIGEST)
        gen = PEER / "wd_study_gen_i1.py"
        output = subprocess.check_output(
            [sys.executable, "-I", "-B", "-c", PRODUCER, str(gen), str(BUNDLE), DIGEST],
            timeout=30)
        tasks = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([task["regime"] for task in tasks], ["W", "L"])
        run = runpy.run_path(str(RUNNER / "wd_study_runner.py"))["run_block"]
        evaluate = runpy.run_path(str(gen))["evaluate_module_trace"]
        for task in tasks:
            with self.subTest(regime=task["regime"]), tempfile.TemporaryDirectory(dir=HERE) as tmp:
                calls, replayed = [], []
                examples = task["public_examples"]
                self.assertTrue(examples)

                def replay(public, trace):
                    replayed.append(trace)
                    return evaluate(public["modules"], trace["module_id"], trace["inputs"])

                def worker(public, job):
                    calls.append((public, job))
                    return dict(status="ok", meter="ok", elapsed_ms=7, verdict="FAULTS",
                                traces=[examples[0]], covered=[examples[0]["module_id"]])

                journal = Path(tmp) / "block"
                result = run(task, journal, worker, best="codex", quota_ok=True,
                             order=["A1", "A2", "A3", "A4"], replay=replay,
                             overhead_ms=100, reducer_ms=200, handoff_ms=300)
                self.assertEqual(json.loads((journal / "complete.json").read_bytes()), result)
                self.assertEqual(len(calls), 17)
                self.assertEqual(replayed, [examples[0]])
                for public, job in calls:
                    self.assertEqual(public, task)
                    if job["pass_index"] == 1:
                        self.assertEqual(job["arm"], "A4")
                        self.assertEqual(job["handoff"], dict(traces=[], coverage=[
                            int(m["module_id"] == examples[0]["module_id"]) for m in task["modules"]]))
                    else:
                        self.assertIsNone(job["handoff"])
                for arm, slots in zip(("A1","A2","A3","A4"), (1,4,4,8)):
                    row = result[arm]
                    self.assertEqual(row["meter"], "ok")
                    self.assertEqual(row["charged_ms"], 300 + 7*slots + (300 if arm=="A4" else 0))
                    self.assertEqual(row["submission"], dict(schema="wd.study.submission.v1",
                        arm=arm, task_id=task["task_id"], verdict="FAULTS", traces=[examples[0]]))
