"""Pure-stdlib synthetic trap test suite for wd_meter_gemini.py (0 repo imports)."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


BUNDLE_ROOT = Path(__file__).resolve().parents[2]
FIXTURES_PATH = Path(__file__).resolve().parent / "fixtures" / "gemini_transcript_cases.json"
METER_MODULE_PATH = BUNDLE_ROOT / "wd_meter_gemini.py"
DEFAULT_SCHEMAS_DIR = BUNDLE_ROOT / "schemas"
DEFAULT_SUPERVISOR_PATH = BUNDLE_ROOT / "wd_study_meter.py"


def _load_meter_module():
    if not METER_MODULE_PATH.is_file():
        raise FileNotFoundError(f"Missing {METER_MODULE_PATH}")
    spec = importlib.util.spec_from_file_location("wd_meter_gemini", METER_MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load spec for {METER_MODULE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wd_meter_gemini"] = mod
    spec.loader.exec_module(mod)
    return mod


def _validate_subset_json_schema(instance, schema, path="$"):
    """Minimal zero-dependency JSON Schema validator supporting Draft 2020-12 subset incl. if/then/else."""
    if not isinstance(schema, dict):
        return
    if "const" in schema:
        if instance != schema["const"]:
            raise AssertionError(f"{path}: expected const {schema['const']!r}, got {instance!r}")
    if "enum" in schema:
        if instance not in schema["enum"]:
            raise AssertionError(f"{path}: {instance!r} not in enum {schema['enum']!r}")
    if "oneOf" in schema:
        matches = 0
        errors = []
        for sub in schema["oneOf"]:
            try:
                _validate_subset_json_schema(instance, sub, path)
                matches += 1
            except AssertionError as exc:
                errors.append(str(exc))
        if matches != 1:
            raise AssertionError(f"{path}: matched {matches} oneOf branches (expected 1): {errors}")
    if "anyOf" in schema:
        errors = []
        for sub in schema["anyOf"]:
            try:
                _validate_subset_json_schema(instance, sub, path)
                break
            except AssertionError as exc:
                errors.append(str(exc))
        else:
            raise AssertionError(f"{path}: matched 0 anyOf branches: {errors}")
    if "allOf" in schema:
        for sub in schema["allOf"]:
            _validate_subset_json_schema(instance, sub, path)

    if "if" in schema:
        cond_ok = True
        try:
            _validate_subset_json_schema(instance, schema["if"], path)
        except AssertionError:
            cond_ok = False
        if cond_ok and "then" in schema:
            _validate_subset_json_schema(instance, schema["then"], path)
        elif (not cond_ok) and "else" in schema:
            _validate_subset_json_schema(instance, schema["else"], path)

    expected_type = schema.get("type")
    if expected_type is not None:
        allowed_types = expected_type if isinstance(expected_type, list) else [expected_type]
        type_ok = False
        for t in allowed_types:
            if t == "null" and instance is None:
                type_ok = True
            elif t == "boolean" and isinstance(instance, bool):
                type_ok = True
            elif t == "integer" and isinstance(instance, int) and not isinstance(instance, bool):
                type_ok = True
            elif t == "number" and isinstance(instance, (int, float)) and not isinstance(instance, bool):
                type_ok = True
            elif t == "string" and isinstance(instance, str):
                type_ok = True
            elif t == "array" and isinstance(instance, list):
                type_ok = True
            elif t == "object" and isinstance(instance, dict):
                type_ok = True
        if not type_ok:
            raise AssertionError(f"{path}: expected type {allowed_types}, got {type(instance).__name__} ({instance!r})")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            raise AssertionError(f"{path}: {instance} < minimum {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            raise AssertionError(f"{path}: {instance} > maximum {schema['maximum']}")

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            raise AssertionError(f"{path}: len({instance!r}) < minLength {schema['minLength']}")

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            raise AssertionError(f"{path}: len < minItems {schema['minItems']}")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            raise AssertionError(f"{path}: len > maxItems {schema['maxItems']}")
        if isinstance(schema.get("items"), dict):
            for idx, item in enumerate(instance):
                _validate_subset_json_schema(item, schema["items"], f"{path}[{idx}]")

    if isinstance(instance, dict):
        for req in schema.get("required", []):
            if req not in instance:
                raise AssertionError(f"{path}: missing required key {req!r}")
        props = schema.get("properties", {})
        addl = schema.get("additionalProperties", True)
        for k, v in instance.items():
            if k in props:
                _validate_subset_json_schema(v, props[k], f"{path}.{k}")
            elif addl is False:
                raise AssertionError(f"{path}: unexpected additional key {k!r}")
            elif isinstance(addl, dict):
                _validate_subset_json_schema(v, addl, f"{path}.{k}")


class TestWdMeterGeminiTraps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_bundle = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))
        cls.meter = _load_meter_module()
        schemas_dir_env = os.environ.get("WD_STUDY_SCHEMAS_DIR", "").strip()
        schemas_dir = Path(schemas_dir_env) if schemas_dir_env else DEFAULT_SCHEMAS_DIR
        cls.meter_schema = None
        candidate = schemas_dir / "meter_row.schema.json"
        if candidate.is_file():
            cls.meter_schema = json.loads(candidate.read_text(encoding="utf-8"))

    def _write_case_jsonl(self, tmp_dir: Path, case: dict) -> Path:
        p = tmp_dir / f"{case['case_id']}.jsonl"
        raw_lines = [json.dumps(obj, separators=(",", ":")) for obj in case["lines"]]
        if "raw_append" in case:
            raw_lines.append(case["raw_append"])
        p.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
        return p

    def test_zero_repo_imports_in_source(self):
        src = METER_MODULE_PATH.read_text(encoding="utf-8")
        for forbidden in ("import waggledance", "from waggledance", "from tools.", "import tools."):
            self.assertNotIn(forbidden, src)

    def test_all_synthetic_trap_cases(self):
        self.assertIsNotNone(self.meter_schema, "meter_row.schema.json must be present for schema check")
        with tempfile.TemporaryDirectory() as td:
            tmp_dir = Path(td)
            for case in self.fixture_bundle["cases"]:
                with self.subTest(case_id=case["case_id"]):
                    transcript_path = self._write_case_jsonl(tmp_dir, case)

                    # 1. Test supervisor adapter contract `parse_gemini(events)`
                    raw_text_lines = transcript_path.read_text(encoding="utf-8").splitlines()
                    adapter_out = self.meter.parse_gemini(
                        raw_text_lines,
                        expected_model=case.get("expected_model"),
                        min_created_at_utc=case.get("min_created_at_utc"),
                    )

                    # 2. Test detailed breakdown + full schema-bound `build_gemini_meter_row`
                    detailed = self.meter.parse_gemini_detailed(
                        transcript_path,
                        expected_model=case.get("expected_model"),
                        min_created_at_utc=case.get("min_created_at_utc"),
                    )
                    row = self.meter.build_gemini_meter_row(
                        transcript_path,
                        task_id="task-w1-001",
                        arm="A3",
                        slot=3,
                        pass_index=0,
                        attempt=0,
                        session_id=f"conv-{case['case_id']}",
                        expected_model=case.get("expected_model"),
                        min_created_at_utc=case.get("min_created_at_utc"),
                        elapsed_ms=12345,
                        reserved_tokens=50000,
                    )

                    serialized = json.dumps(row, sort_keys=True)
                    if "privacy_sentinel" in case:
                        self.assertNotIn(case["privacy_sentinel"], serialized)
                        self.assertNotIn(case["privacy_sentinel"], json.dumps(detailed))

                    _validate_subset_json_schema(row, self.meter_schema)

                    if case["expect_status"] == "ok":
                        self.assertEqual(row["status"], "ok")
                        self.assertIsNotNone(adapter_out)
                        exp = case["expected_totals"]
                        exp_prompt_total = exp["input_tokens"] + exp["cache_read_tokens"]
                        exp_grand_total = exp_prompt_total + exp["output_tokens"]

                        self.assertEqual(adapter_out["input_tokens"], exp_prompt_total)
                        self.assertEqual(adapter_out["output_tokens"], exp["output_tokens"])
                        self.assertEqual(adapter_out["total_tokens"], exp_grand_total)
                        self.assertEqual(row["usage"], adapter_out)

                        bd = detailed["breakdown"]
                        self.assertEqual(bd["uncached_input_tokens"], exp["input_tokens"])
                        self.assertEqual(bd["cached_input_tokens"], exp["cache_read_tokens"])
                        self.assertEqual(bd["planner_calls"], exp["planner_calls"])
                        self.assertEqual(bd["checkpoint_calls"], exp["checkpoint_calls"])
                        self.assertEqual(bd["calls_count"], exp["inference_calls"])
                    else:
                        self.assertIsNone(adapter_out)
                        self.assertEqual(row["status"], "unknown")
                        # Critical Study-W1 invariant: unknown meter NEVER emits 0 tokens!
                        self.assertIsNone(row["usage"])
                        self.assertIn(case["expect_error_code"], row["reason"])

    def test_missing_and_empty_file_fail_closed_to_unknown(self):
        self.assertIsNotNone(self.meter_schema)
        with tempfile.TemporaryDirectory() as td:
            missing_path = Path(td) / "does_not_exist.jsonl"
            self.assertIsNone(self.meter.parse_gemini(missing_path))
            row_missing = self.meter.build_gemini_meter_row(
                missing_path,
                task_id="task-w1-002",
                arm="A1",
                slot=0,
            )
            _validate_subset_json_schema(row_missing, self.meter_schema)
            self.assertEqual(row_missing["status"], "unknown")
            self.assertIsNone(row_missing["usage"])

            empty_path = Path(td) / "empty.jsonl"
            empty_path.write_text("", encoding="utf-8")
            self.assertIsNone(self.meter.parse_gemini(empty_path))
            row_empty = self.meter.build_gemini_meter_row(
                empty_path,
                task_id="task-w1-002",
                arm="A1",
                slot=0,
            )
            _validate_subset_json_schema(row_empty, self.meter_schema)
            self.assertEqual(row_empty["status"], "unknown")
            self.assertIsNone(row_empty["usage"])

        # Invalid UTF-8 byte stream trap caught by codex-tools-1 peer check
        self.assertIsNone(self.meter.parse_gemini([bytes([255])]))
        bad_bytes_res = self.meter.parse_gemini_detailed([bytes([255])])
        self.assertEqual(bad_bytes_res["status"], "unknown")
        self.assertIsNone(bad_bytes_res["usage"])

    def test_cli_json_roundtrip_and_schema(self):
        case = self.fixture_bundle["cases"][0]
        with tempfile.TemporaryDirectory() as td:
            transcript_path = self._write_case_jsonl(Path(td), case)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(METER_MODULE_PATH),
                    "--transcript",
                    str(transcript_path),
                    "--task-id",
                    "task-cli-01",
                    "--arm",
                    "A3",
                    "--slot",
                    "3",
                    "--pass-index",
                    "0",
                    "--attempt",
                    "0",
                    "--expected-model",
                    case["expected_model"],
                    "--min-created-at-utc",
                    case["min_created_at_utc"],
                    "--session-id",
                    "conv-cli-01",
                    "--elapsed-ms",
                    "5000",
                    "--reserved-tokens",
                    "50000",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            out = json.loads(proc.stdout)
            _validate_subset_json_schema(out, self.meter_schema)
            self.assertEqual(out["status"], "ok")
            self.assertEqual(out["usage"]["input_tokens"], 9809 + 30040)
            self.assertEqual(out["usage"]["output_tokens"], 1645)
            self.assertEqual(out["usage"]["total_tokens"], 9809 + 30040 + 1645)
            self.assertNotIn(case["privacy_sentinel"], proc.stdout)

    def test_interoperability_with_tools_supervisor_when_present(self):
        sup_env = os.environ.get("WD_STUDY_SUPERVISOR_PATH", "").strip()
        sup_path = Path(sup_env) if sup_env else DEFAULT_SUPERVISOR_PATH
        if not sup_path.is_file():
            self.skipTest("wd_study_meter.py not present")
        spec = importlib.util.spec_from_file_location("wd_study_meter", sup_path)
        sup_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sup_mod)

        now_ms = [1000]
        sup = sup_mod.Supervisor(
            token_cap=2_000_000,
            pins={"gemini": ("gemini-4-carbon-high", "agy-1.0")},
            adapters={"gemini": self.meter.parse_gemini},
            clock=lambda: now_ms[0],
        )
        # 1. Compacted CHECKPOINT session reconciles cleanly against account_delta
        compacted_case = self.fixture_bundle["cases"][1]
        sup.begin(
            task_id="t1",
            arm="A3",
            slot=2,
            pass_index=0,
            attempt=0,
            session_id="gem-s1",
            vendor="gemini",
            model="gemini-4-carbon-high",
            version="agy-1.0",
            account="gem-acct-1",
            exclusive=True,
            worst_case=600_000,
        )
        now_ms[0] = 15_000
        expected_total = 12517 + 523505 + 5613
        row_ok = sup.finish("gem-s1", compacted_case["lines"], account_delta=expected_total)
        _validate_subset_json_schema(row_ok, self.meter_schema)
        self.assertEqual(row_ok["status"], "ok")
        self.assertEqual(row_ok["usage"]["total_tokens"], expected_total)
        self.assertEqual(sup.total(), expected_total)

        # 2. Error turn fails closed -> Supervisor marks row & study total unknown (None)
        err_case = self.fixture_bundle["cases"][4]
        sup.begin(
            task_id="t2",
            arm="A3",
            slot=2,
            pass_index=0,
            attempt=0,
            session_id="gem-s2",
            vendor="gemini",
            model="gemini-4-carbon-high",
            version="agy-1.0",
            account="gem-acct-1",
            exclusive=True,
            worst_case=100_000,
        )
        now_ms[0] = 25_000
        row_err = sup.finish("gem-s2", err_case["lines"], account_delta=4200)
        _validate_subset_json_schema(row_err, self.meter_schema)
        self.assertEqual(row_err["status"], "unknown")
        self.assertIsNone(row_err["usage"])
        self.assertIsNone(sup.total())


if __name__ == "__main__":
    unittest.main()
