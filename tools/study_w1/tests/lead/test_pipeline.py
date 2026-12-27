"""Stage 0 integration with disposable fixtures and a synthetic clock."""
import hashlib
import importlib.util

import json
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class OfflinePipeline(unittest.TestCase):
    def test_four_arms_meter_binding_and_clean_controls(self):
        gen = load("wd_study_gen_i1")
        runner = load("wd_study_runner")
        meter = load("wd_study_meter")
        scorer = load("wd_study_scorer")
        templates = ROOT / "templates/combined-2b.json"
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            public, private = out / "public", out / "private"
            args = dict(templates_path=templates, seed_hex="ab"*32, n_w=4, n_l=4,
                        tasks_out=public, key_out=private, leak_n=8)
            args["templates_sha256"] = hashlib.sha256(templates.read_bytes()).hexdigest()
            gen.generate_study_dataset(**args)
            ticks = [0]
            usage = dict(input_tokens=2, output_tokens=1, total_tokens=3, cached_input_tokens=0, reasoning_output_tokens=0)
            sup = meter.Supervisor(1000, {v: ("stub", "1") for v in runner.VENDORS},
                                   adapters={v: lambda events: dict(input_tokens=2, output_tokens=1, total_tokens=3) for v in runner.VENDORS},
                                   clock=lambda: ticks[0])
            runs = {}
            rows = []

            def worker(task, job):
                vendor = job["vendor"]
                sid = f"synthetic-{len(rows)}"
                sup.begin(task_id=task["task_id"], session_id=sid, vendor=vendor,
                          model="stub", version="1", account=vendor, exclusive=True,
                          worst_case=4, **{k: job[k] for k in ("arm","slot","pass_index","attempt")})
                ticks[0] += 1
                rows.append(sup.finish(sid, [dict(type="event_msg", payload=dict(
                    type="token_count", info=dict(total_token_usage=usage, last_token_usage=usage)))], 3))
                return dict(elapsed_ms=1, status="ok", meter=rows[-1]["status"],
                            verdict="CLEAN", traces=[])

            for path in sorted((public / "tasks").glob("*.json")):
                task = json.loads(path.read_bytes())
                tid = task["task_id"]
                journal = out / tid
                runner.run_block(task, journal, worker, best="codex", quota_ok=True)
                arms = json.loads((journal / "complete.json").read_bytes())
                for arm, entry in arms.items():
                    self.assertEqual(entry.pop("meter"), "ok")
                    entry["meter_rows"] = [r for r in rows if r["task_id"] == tid and r["arm"] == arm]
                    self.assertEqual(len(entry["meter_rows"]), {"A1":1,"A2":4,"A3":4,"A4":8}[arm])
                runs[tid] = arms
            self.assertEqual(sup.total(), 8*17*3)

            def score():
                file = out / "runs.json"
                file.write_text(json.dumps(runs), encoding="utf-8")
                return scorer.score_study_directory(tasks_dir=public, key_dir=private,
                                                    runs_path=file, expected_n_w=4, expected_n_l=4)["per_task_details"]

            report = score()
            self.assertEqual(len(report), 8)
            for arm in runner.ARMS:
                self.assertEqual(sorted(r[arm]["m1_f1"] for r in report.values()), [0]*6 + [1]*2)
            original = json.dumps(runs)
            tid = next(iter(runs))
            runs[tid]["A1"]["meter_rows"] = []
            runs[tid]["A2"]["meter_rows"].pop()
            runs[tid]["A3"]["meter_rows"][0]["task_id"] = "elsewhere"
            runs[tid]["A4"]["meter_rows"][0]["arm"] = "A1"
            damaged = score()[tid]
            for arm in runner.ARMS:
                with self.subTest(arm=arm):
                    self.assertIsNone(damaged[arm]["m1_f1"])

            runs = json.loads(original)
            runs[tid]["A1"]["meter_rows"][0]["elapsed_ms"] = 600001
            runs[tid]["A2"]["meter_rows"][0]["reserved_tokens"] = 1
            runs[tid]["A3"]["meter_rows"][0]["usage"]["cached_input_tokens"] = -1
            runs[tid]["A4"]["meter_rows"][0]["usage"]["reasoning_tokens"] = 999
            damaged = score()[tid]
            for arm in runner.ARMS:
                with self.subTest(arm=arm):
                    self.assertIsNone(damaged[arm]["m1_f1"])
