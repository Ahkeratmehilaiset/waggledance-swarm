"""Stage 0 integration with disposable fixtures and a synthetic clock."""
import hashlib
import importlib.util

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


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
            frozen = dict(seed_commitment_sha256=hashlib.sha256(bytes.fromhex("ab"*32)).hexdigest(),
                          time_policy_sha256=hashlib.sha256((ROOT / "time-policy.json").read_bytes()).hexdigest(),
                          templates_sha256=args["templates_sha256"], budget_ms=600000,
                          best_solo="codex", models={v:"stub" for v in runner.VENDORS})
            scorer.verify_commitments(public, private, frozen, 600000)
            with self.assertRaisesRegex(ValueError, "commitment"):
                scorer.verify_commitments(public, private, dict(frozen, seed_commitment_sha256="0"*64), 600000)
            file = next((private / "oracles").glob("*.json"))
            pristine = file.read_bytes()
            file.write_bytes(pristine + b" ")
            with self.assertRaisesRegex(ValueError, "Committed file"):
                scorer.verify_commitments(public, private, frozen, 600000)
            file.write_bytes(pristine)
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
                sup.stop(sid)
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
            self.assertEqual(report[tid]["A1"]["tokens_by_vendor"], {"codex": 3})
            self.assertEqual(report[tid]["A4"]["crash_count"], 0)
            summaries = scorer.score_study_directory(
                tasks_dir=public, key_dir=private, runs_path=out / "runs.json",
                expected_n_w=4, expected_n_l=4)["arm_summaries"]
            for regime in ("W", "L"):
                for stats in summaries[regime].values():
                    self.assertEqual(stats["m1_fault_observed_mean"], 0.25)
                    self.assertEqual(stats["pool_observed_tasks"], 4)
                    self.assertEqual(stats["pool"], dict(raw=0, distinct=0, redundant=0, truncated=0))
            pool = runs[tid]["A1"]["pool"]
            pool["raw"] = 1
            with self.assertRaisesRegex(ValueError, "Inconsistent witness pool"):
                score()
            pool["raw"] = 0
            original = json.dumps(runs)
            last = runs[next(reversed(runs))]
            for row in last["A2"]["meter_rows"]:
                row["model"] = "drift"
            with self.assertRaisesRegex(ValueError, "Model drift"):
                score()
            runs = json.loads(original)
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

class EvidenceRegression(unittest.TestCase):
    def test_partial_journal_keeps_only_published_arm(self):
        scorer = load("wd_study_scorer")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task = root / "task"
            task.mkdir()
            (task / "block.json").write_text('{"task_id":"task"}', encoding="utf-8")
            result = {"submission": {"arm": "A1", "task_id": "task"}}
            (task / "A1-result.json").write_text(json.dumps(result), encoding="utf-8")
            (task / "A2-result.partial").write_bytes(b"{")
            runs, _, _ = scorer._load_runs_and_independent_meters(root, None)
            self.assertEqual(runs, {"task": {"A1": result}})
            (task / "complete.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Conflicting"):
                scorer._load_runs_and_independent_meters(root, None)
            (task / "block.json").write_text('{"task_id":"other"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "identity"):
                scorer._load_runs_and_independent_meters(root, None)

    def test_strict_requires_separate_meter_rows(self):
        scorer = load("wd_study_scorer")
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(ValueError, "independent meter"):
                scorer.score_study_directory(tasks_dir=td, key_dir=td, runs_path=td,
                                             strict_committed=True)

    def test_single_vendor_cannot_stand_in_for_mixed_slots(self):
        scorer = load("wd_study_scorer")
        for arm in ("A3", "A4"):
            rows = [
                dict(schema="wd.study.meter_row.v1", task_id="T", arm=arm, slot=i,
                     pass_index=j, attempt=0, session_id=f"{j}-{i}", vendor=v,
                     model="stub", elapsed_ms=1, reserved_tokens=5, status="ok",
                     reason="end", usage=dict(input_tokens=2, output_tokens=1, total_tokens=3))
                for j in range(2 if arm == "A4" else 1)
                for i, v in enumerate(scorer.VENDORS)
            ]

            def check():
                return scorer.validate_arm_meter_evidence(
                    {"meter_rows": rows}, expected_task_id="T",
                    expected_arm=arm, duplicate_session_ids=set())[0]

            self.assertTrue(check())
            for row in rows:
                row["vendor"] = "codex"
            self.assertFalse(check())


    def test_solo_calibration_requires_all_192_rows(self):
        scorer = load("wd_study_scorer")
        gen = load("wd_study_gen_i1")
        templates = ROOT / "templates/combined-2b.json"
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            public, private = out / "public", out / "private"
            gen.generate_study_dataset(templates_path=templates, seed_hex="ac"*32, n_w=12, n_l=12,
                tasks_out=public, key_out=private, leak_n=8,
                templates_sha256=hashlib.sha256(templates.read_bytes()).hexdigest())
            screen = out / "screen.json"
            counts = {v: dict(half_correct=23, full_correct=96) for v in scorer.VENDORS}
            for v in scorer.VENDORS:
                for repeat in (1, 2):
                    name = f"{v}-{repeat}"
                    rows, runs = [], {}
                    for path in (public / "tasks").glob("*.json"):
                        tid = path.stem
                        sub = dict(schema="wd.study.submission.v1", task_id=tid,
                                   arm="A1", verdict="CLEAN", traces=[])
                        runs[tid] = {"A1": dict(charged_ms=2, submission=sub)}
                        rows.append(dict(schema="wd.study.meter_row.v1", task_id=tid,
                            arm="A1", slot=0, pass_index=0, attempt=0, vendor=v, model="stub",
                            session_id=f"{name}-{tid}", elapsed_ms=1, reserved_tokens=5,
                            status="ok", reason="end", usage=dict(input_tokens=2,
                            output_tokens=1, total_tokens=3)))
                    (out / (name+".json")).write_bytes(json.dumps(runs).encode())
                    meters = out / (name+".jsonl")
                    meters.write_bytes(b"\n".join(json.dumps(r).encode() for r in rows))

            commitments = dict(seed_commitment_sha256=hashlib.sha256(bytes.fromhex("ac"*32)).hexdigest(),
                               practice_limit_ms=600000,
                               time_policy_sha256=hashlib.sha256((ROOT / "time-policy.json").read_bytes()).hexdigest(),
                               templates_sha256=hashlib.sha256(templates.read_bytes()).hexdigest())

            def check():
                screen.write_bytes(json.dumps(counts).encode())
                return scorer.score_practice(public, private, out, out, screen, 600000, commitments)

            result = check()
            self.assertEqual(result["practice_budget_ms"], 600000)
            self.assertEqual(result["time_policy_sha256"], commitments["time_policy_sha256"])
            self.assertEqual(result["best_solo"], "codex")
            self.assertTrue(result["room_eligible"])
            self.assertEqual(result["vendors"]["codex"]["mean_m1_fault"], 0.25)
            for i in (0, 9, 10, 90, 91, 100):
                self.assertEqual(scorer.practice_eligible(scorer.Fraction(i, 100)), 10 <= i <= 90)
            leak = private / "leak_screen_oracle.json"
            pristine = leak.read_bytes()
            leak.write_bytes(pristine+b" ")
            with self.assertRaisesRegex(ValueError, "screen digest"):
                check()
            leak.write_bytes(pristine)
            original = commitments["templates_sha256"]
            commitments["templates_sha256"] = "0"*64
            with self.assertRaisesRegex(ValueError, "commitment"):
                check()
            commitments["templates_sha256"] = original
            counts["grok"]["half_correct"] = 24
            self.assertIsNone(check()["best_solo"])
            meters.write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "Incomplete practice"):
                check()


    def test_holm_cannot_borrow_rejections_from_unknown_contrasts(self):
        scorer = load("wd_study_scorer")
        records = []
        for i in range(8):
            records.extend([
                dict(task_id=f"W{i}", regime="W",
                     scores=dict(A1=int(i == 7), A2=1, A3=1, A4=0)),
                dict(task_id=f"L{i}", regime="L",
                     scores=dict(A1=0.5, A2=0.5, A3=None, A4=0)),
            ])
        result = scorer.analyze_paired_study(records, expected_n_w=8, expected_n_l=8)
        row = result["primary_contrasts"]["W:A3-A1"]
        # Either uniform endpoint makes both L differences significant.
        # Filling every missing L score with 0.5 eliminates that advantage.
        self.assertTrue(row["holm_manski_low"]["reject"])
        self.assertTrue(row["holm_manski_high"]["reject"])
        self.assertFalse(row["holm_conservative"]["reject"])
        self.assertEqual(row["verdict"], "no answer")

    def test_strict_assignment_and_block_order(self):
        scorer = load("wd_study_scorer")
        freeze = dict(best_solo="codex", models={v:"stub" for v in scorer.VENDORS}, budget_ms=600000)
        block = dict(best="codex", study=True, replay_supplied=True, budget_ms=600000, order=["A2","A4","A1","A3"])
        self.assertEqual(scorer.verify_block(block, freeze), block["order"])
        with self.assertRaises(ValueError):
            scorer.verify_block(dict(block, order=["A1"]*4), freeze)
        with self.assertRaisesRegex(ValueError, "public replay"):
            scorer.verify_block(dict(block, replay_supplied=False), freeze)
        for arm in scorer.ARMS:
            row = dict(slot=0, model="wrong", vendor="codex", status="unknown")
            with self.assertRaisesRegex(ValueError, "Model or vendor"):
                scorer.verify_assignment([row], arm, freeze)

    def test_scorer_uses_its_own_generator(self):
        scorer = load("wd_study_scorer")
        with patch.dict("sys.modules", {"wd_study_gen_i1": None}):
            evaluate = scorer._load_evaluator()
            self.assertEqual(Path(evaluate.__code__.co_filename).resolve(), ROOT / "wd_study_gen_i1.py")


class TimePolicy(unittest.TestCase):
    def setUp(self):
        self.scorer = load("wd_study_scorer")
        self.policy = dict(schema="wd.study.time_policy.v1", practice_limit_ms=600000,
                           grid_ms=[300000, 400000, 500000, 600000])
        self.files = {}
        self.pin(json.dumps(self.policy).encode())
        files = self.files
        reader = patch.object(Path, "read_bytes", lambda path: files[path])
        reader.start()
        self.addCleanup(reader.stop)
        dataset = patch.object(self.scorer, "verify_dataset")
        self.dataset = dataset.start()
        self.addCleanup(dataset.stop)

    def pin(self, raw):
        digest = hashlib.sha256(raw).hexdigest()
        self.files[ROOT / "time-policy.json"] = raw
        manifest = dict(templates_sha256="a"*64, sha256={"time-policy.json": digest})
        self.files[ROOT / "MANIFEST-S0.json"] = json.dumps(manifest).encode()
        common = dict(templates_sha256="a"*64, seed_commitment_sha256="b"*64,
                      time_policy_sha256=digest)
        self.practice = dict(common, practice_limit_ms=600000)
        self.freeze = dict(common, budget_ms=600000, best_solo="codex",
                           models=dict.fromkeys(self.scorer.VENDORS, "stub"))

    def grade(self, commitments, budget=600000):
        return self.scorer.score_practice("public", "private", "runs", "meters",
                                          "screen", budget, commitments)

    def test_policy_shape_even_when_rehashed(self):
        for changes in (dict(schema="other"), dict(extra=True), dict(practice_limit_ms=500000),
                        dict(practice_limit_ms=600000.0), dict(practice_limit_ms=True),
                        dict(grid_ms=[300000.0, 400000, 500000, 600000]),
                        dict(grid_ms=[400000, 300000, 500000, 600000])):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "policy"):
                self.pin(json.dumps(dict(self.policy, **changes)).encode())
                self.grade(self.practice)
        self.dataset.assert_not_called()

    def test_manifest_raw_digest_and_duplicates(self):
        self.files[ROOT / "time-policy.json"] += b" "
        with self.assertRaisesRegex(ValueError, "policy"):
            self.grade(self.practice)
        self.pin(json.dumps(self.policy).encode())
        self.files[ROOT / "MANIFEST-S0.json"] = b'{"sha256":{}}'
        with self.assertRaisesRegex(ValueError, "manifest"):
            self.grade(self.practice)
        with patch.object(Path, "read_bytes", side_effect=FileNotFoundError), self.assertRaises(ValueError):
            self.grade(self.practice)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.scorer._freeze_json(b'{"budget_ms":300000,"budget_ms":600000}')
        self.dataset.assert_not_called()

    def test_exact_practice_commitments(self):
        for field in self.practice:
            bad = self.practice.copy()
            del bad[field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.grade(bad)
        for changes in (dict(extra=1), dict(practice_limit_ms=600000.0),
                        dict(practice_limit_ms=300000), dict(time_policy_sha256="0"*64),
                        dict(templates_sha256="0"*64), dict(seed_commitment_sha256="bad")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.grade(dict(self.practice, **changes))
        self.files[Path("commitments")] = json.dumps(self.practice).encode()
        with self.assertRaisesRegex(ValueError, "budget"):
            self.scorer._main(["--tasks-dir", "public", "--key-dir", "private", "--runs", "runs",
                               "--meters", "meters", "--practice-screen", "screen",
                               "--practice-commitments", "commitments", "--budget-ms", "300000"])
        self.dataset.assert_not_called()

    def test_stage3_before_dataset(self):
        verify = self.scorer.verify_commitments
        missing = self.freeze.copy()
        del missing["time_policy_sha256"]
        for freeze, budget in ((missing, 600000), (dict(self.freeze, time_policy_sha256="0"*64), 600000),
                               (dict(self.freeze, budget_ms=600000.0), 600000),
                               (dict(self.freeze, budget_ms=300000), 300000),
                               (self.freeze, 500000), (self.freeze, 600000.0)):
            with self.subTest(freeze=freeze, budget=budget), self.assertRaises(ValueError):
                verify(None, None, freeze, budget)
        self.dataset.assert_not_called()
        verify(None, None, self.freeze, 600000)
        self.dataset.assert_called_once_with(None, None, self.freeze)

    def test_practice_report(self):
        hashes = {}
        paths = []
        for i in range(24):
            tid = str(i)
            path = Path("public/tasks") / (tid + ".json")
            paths.append(path)
            raw = json.dumps(dict(task_id=tid, regime="WL"[i // 12])).encode()
            self.files[path] = raw
            hashes[tid] = hashlib.sha256(raw).hexdigest()
            faults = [] if i % 12 < 3 else [dict(author_family="stub", fault_id=tid)]
            oracle = dict(task_id=tid, public_sha256=hashes[tid], faults=faults)
            self.files[Path("private/oracles") / path.name] = json.dumps(oracle).encode()
        self.files[Path("public/public_manifest.json")] = json.dumps(dict(task_public_sha256=hashes)).encode()
        screens = dict.fromkeys(self.scorer.VENDORS, dict(half_correct=23, full_correct=96))
        self.files[Path("screen")] = json.dumps(screens).encode()

        def evidence(path, _):
            vendor = path.stem.rsplit("-", 1)[0]
            runs = {t: {"A1": dict(charged_ms=1)} for t in hashes}
            rows = {(t, "A1"): [dict(vendor=vendor, session_id=path.stem + ":" + t, model="stub")]
                    for t in hashes}
            return runs, rows, set()

        def score(task, oracle, submission, expected_arm):
            return dict(m1_fault=0.5, m1_f1=0.5, planted=bool(oracle["faults"]), f_invalid=0,
                        m2_recall=0, m3_exact=0, matched_fault_ids=[])

        with patch.object(Path, "glob", return_value=paths), \
                patch.object(self.scorer, "_load_runs_and_independent_meters", evidence), \
                patch.object(self.scorer, "validate_arm_meter_evidence", return_value=(True, "")), \
                patch.object(self.scorer, "score_single_submission", score):
            report = self.grade(self.practice)
        self.assertEqual(report["time_policy_sha256"], self.practice["time_policy_sha256"])
        self.assertEqual(report["practice_budget_ms"], 600000)
        self.assertIs(type(report["practice_budget_ms"]), int)
