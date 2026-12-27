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
LEGACY_DIGEST = "fabbcad5ac76d903ab67b8fc47bed3d43e45fb33df3d6da1ace2c4aa315df298"

def template_digest():
    override = os.environ.get("W1_TEMPLATE_SHA256")
    if override is not None:
        return override.lower()
    manifest = json.loads((BUNDLE.parents[1] / "MANIFEST-S0.json").read_bytes())
    return manifest["templates_sha256"].lower()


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
        templates=templates, template_cursor=[0], rng=random.Random(137 + index),
        **({"operator_map": {}} if sys.argv[4] == "legacy" else {}))[0]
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
        digest = template_digest()
        self.assertEqual(hashlib.sha256(BUNDLE.read_bytes()).hexdigest(), digest)
        mode = "legacy" if digest == LEGACY_DIGEST else "declarative"
        gen = PEER / "wd_study_gen_i1.py"
        output = subprocess.check_output(
            [sys.executable, "-I", "-B", "-c", PRODUCER, str(gen), str(BUNDLE), digest, mode],
            timeout=30)
        tasks = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([task["regime"] for task in tasks], ["W", "L"])
        run = runpy.run_path(str(RUNNER / "wd_study_runner.py"))["run_block"]
        api = runpy.run_path(str(gen))
        evaluate = api["evaluate_module_trace"]
        for task in tasks:
            with self.subTest(regime=task["regime"]), tempfile.TemporaryDirectory(dir=HERE) as tmp:
                calls, replayed = [], []
                examples = task["public_examples"]
                self.assertTrue(examples)

                candidate = dict(examples[0], inputs=[19, None, 3])
                actual = evaluate(task["modules"], candidate["module_id"], candidate["inputs"])
                candidate["expected"] = 1 if actual is None else actual + 1
                self.assertNotIn(candidate, examples)

                def replay(public, trace):
                    replayed.append(trace)
                    if mode == "declarative":
                        return api["replay_public_trace"](public, trace)
                    return evaluate(public["modules"], trace["module_id"], trace["inputs"])

                def worker(public, job):
                    calls.append((public, job))
                    return dict(status="ok", meter="ok", elapsed_ms=7, verdict="FAULTS",
                                traces=[candidate], covered=[examples[0]["module_id"]])

                journal = Path(tmp) / "block"
                result = run(task, journal, worker, best="codex", quota_ok=True,
                             order=["A1", "A2", "A3", "A4"], replay=replay,
                             overhead_ms=100, reducer_ms=200, handoff_ms=300)
                self.assertEqual(json.loads((journal / "complete.json").read_bytes()), result)
                self.assertEqual(len(calls), 17)
                self.assertEqual(replayed, [candidate])
                for public, job in calls:
                    self.assertEqual(public, task)
                    if job["pass_index"] == 1:
                        self.assertEqual(job["arm"], "A4")
                        self.assertEqual(job["handoff"], dict(traces=[candidate], coverage=[
                            int(m["module_id"] == examples[0]["module_id"]) for m in task["modules"]]))
                    else:
                        self.assertIsNone(job["handoff"])
                for arm, slots in zip(("A1","A2","A3","A4"), (1,4,4,8)):
                    row = result[arm]
                    self.assertEqual(row["meter"], "ok")
                    self.assertEqual(row["charged_ms"], 300 + 7*slots + (300 if arm=="A4" else 0))
                    self.assertEqual(row["submission"], dict(schema="wd.study.submission.v1",
                        arm=arm, task_id=task["task_id"], verdict="FAULTS", traces=[candidate]))

    def test_large_sum_does_not_interrupt_replay_or_later_arms(self):
        replay = runpy.run_path(str(PEER / "wd_study_gen_i1.py"))["replay_public_trace"]
        run = runpy.run_path(str(RUNNER / "wd_study_runner.py"))["run_block"]
        modules = []
        for i in range(5):
            mid = f"m{i:02}"
            source = dict(schema="wd.study.declarative_module.v1", module_id=mid,
                          depends_on=None, expr=dict(op="sum", items=dict(stream="inputs")))
            modules.append(dict(module_id=mid, source=json.dumps(source)))
        task = dict(schema="wd.study.public_task.v1", regime="W", task_id="sum",
                    spec="Sum present values.", modules=modules)
        bad = dict(module_id="m00", inputs=[10**30, 1], expected=0)
        good = dict(module_id="m01", inputs=[1, 2], expected=4)
        with self.assertRaisesRegex(ValueError, "magnitude"):
            replay(task, bad)
        calls = []

        def worker(public, job):
            calls.append(job)
            return dict(status="ok", meter="ok", elapsed_ms=1,
                        verdict="FAULTS", traces=[bad, good])

        order = ["A4", "A2", "A1", "A3"]
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            journal = Path(tmp) / "block"
            result = run(task, journal, worker, best="codex", quota_ok=True,
                         study=True, replay=replay, order=order)
            self.assertEqual(json.loads((journal / "block.json").read_bytes())["order"], order)
            self.assertEqual(json.loads((journal / "complete.json").read_bytes()), result)
            self.assertEqual(list(result), order)
            self.assertEqual(len(calls), 17)
            for job in calls[4:8]:
                self.assertEqual(job["handoff"], dict(coverage=[0,1,0,0,0], traces=[good]))
            self.assertEqual(result["A4"]["replay_error_count"], 1)
            self.assertEqual(result["A4"]["replay_status"], "partial")
            for row in result.values():
                self.assertCountEqual(row["submission"]["traces"], [bad, good])
