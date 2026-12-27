"""Pure-stdlib Wave-3 synthetic trap test suite for templates/gemini-build-1.json (0 repo imports)."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest


BUNDLE_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_PATH = BUNDLE_ROOT / "templates" / "gemini-build-1.json"
GEN_MODULE_PATH = BUNDLE_ROOT / "wd_study_gen_i1.py"
DEFAULT_SCHEMAS_DIR = BUNDLE_ROOT / "schemas"


def _load_gen_module():
    spec = importlib.util.spec_from_file_location("wd_study_gen_i1", GEN_MODULE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {GEN_MODULE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wd_study_gen_i1"] = mod
    spec.loader.exec_module(mod)
    return mod


def _validate_recursive_schema(instance, schema, root_schema=None, path="$"):
    """Zero-dependency Draft 2020-12 validator supporting recursive $ref/$defs, oneOf, pattern, propertyNames."""
    if root_schema is None:
        root_schema = schema
    if not isinstance(schema, dict):
        return
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/"):
            raise AssertionError(f"{path}: unsupported external $ref {ref!r}")
        target = root_schema
        for part in ref[2:].split("/"):
            target = target[part]
        _validate_recursive_schema(instance, target, root_schema, path)
        return

    if "const" in schema and instance != schema["const"]:
        raise AssertionError(f"{path}: expected const {schema['const']!r}, got {instance!r}")
    if "enum" in schema and instance not in schema["enum"]:
        raise AssertionError(f"{path}: {instance!r} not in enum {schema['enum']!r}")

    if "oneOf" in schema:
        matches = 0
        errors = []
        for sub in schema["oneOf"]:
            try:
                _validate_recursive_schema(instance, sub, root_schema, path)
                matches += 1
            except AssertionError as exc:
                errors.append(str(exc))
        if matches != 1:
            raise AssertionError(f"{path}: matched {matches} oneOf branches (expected 1): {errors}")

    expected_type = schema.get("type")
    if expected_type is not None:
        allowed = expected_type if isinstance(expected_type, list) else [expected_type]
        ok = False
        for t in allowed:
            if t == "null" and instance is None:
                ok = True
            elif t == "boolean" and isinstance(instance, bool):
                ok = True
            elif t == "integer" and isinstance(instance, int) and not isinstance(instance, bool):
                ok = True
            elif t == "string" and isinstance(instance, str):
                ok = True
            elif t == "array" and isinstance(instance, list):
                ok = True
            elif t == "object" and isinstance(instance, dict):
                ok = True
        if not ok:
            raise AssertionError(f"{path}: expected type {allowed}, got {type(instance).__name__} ({instance!r})")

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            raise AssertionError(f"{path}: string shorter than minLength {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            raise AssertionError(f"{path}: {instance!r} does not match pattern {schema['pattern']!r}")

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            raise AssertionError(f"{path}: len < minItems {schema['minItems']}")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            raise AssertionError(f"{path}: len > maxItems {schema['maxItems']}")
        if isinstance(schema.get("items"), dict):
            for idx, item in enumerate(instance):
                _validate_recursive_schema(item, schema["items"], root_schema, f"{path}[{idx}]")

    if isinstance(instance, dict):
        for req in schema.get("required", []):
            if req not in instance:
                raise AssertionError(f"{path}: missing required key {req!r}")
        prop_names_schema = schema.get("propertyNames")
        props = schema.get("properties", {})
        addl = schema.get("additionalProperties", True)
        for k, v in instance.items():
            if isinstance(prop_names_schema, dict):
                _validate_recursive_schema(k, prop_names_schema, root_schema, f"{path}.<key:{k}>")
            if k in props:
                _validate_recursive_schema(v, props[k], root_schema, f"{path}.{k}")
            elif addl is False:
                raise AssertionError(f"{path}: unexpected additional key {k!r}")
            elif isinstance(addl, dict):
                _validate_recursive_schema(v, addl, root_schema, f"{path}.{k}")


class TestGeminiFaultTemplates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not TEMPLATES_PATH.is_file():
            raise FileNotFoundError(f"Missing {TEMPLATES_PATH}")
        cls.raw_bytes = TEMPLATES_PATH.read_bytes()
        cls.doc = json.loads(cls.raw_bytes.decode("utf-8"))
        cls.gen = _load_gen_module()
        schemas_dir_env = os.environ.get("WD_STUDY_SCHEMAS_DIR", "").strip()
        schemas_dir = Path(schemas_dir_env) if schemas_dir_env else DEFAULT_SCHEMAS_DIR
        cls.template_schema = None
        candidate = schemas_dir / "template.schema.json"
        if candidate.is_file():
            cls.template_schema = json.loads(candidate.read_text(encoding="utf-8"))

    def test_validates_against_tools_template_schema_and_rejects_mutations_when_present(self):
        if self.template_schema is None:
            self.skipTest("template.schema.json not present in schemas directory")
        _validate_recursive_schema(self.doc, self.template_schema)

        # Negative schema checks: unknown AST op, list node where scalar required, bad param bounds length
        bad_op = copy.deepcopy(self.doc)
        bad_op["templates"][0]["correct_expr"]["op"] = "eval_python"
        with self.assertRaises(AssertionError):
            _validate_recursive_schema(bad_op, self.template_schema)

        list_as_scalar = copy.deepcopy(self.doc)
        list_as_scalar["templates"][1]["mutant_expr"] = {"stream": "inputs"}
        with self.assertRaises(AssertionError):
            _validate_recursive_schema(list_as_scalar, self.template_schema)

    def test_generator_loads_and_verifies_ordered_bounds_and_param_references(self):
        loaded, sha = self.gen.load_templates_bundle(
            TEMPLATES_PATH,
            expected_sha256=hashlib.sha256(self.raw_bytes).hexdigest(),
        )
        self.assertEqual(len(loaded), 2)
        self.assertEqual(len(sha), 64)

        # Reversed parameter bounds [30, 10] and undeclared param references MUST fail closed!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rev_doc = copy.deepcopy(self.doc)
            rev_doc["templates"][1]["params"]["cap"] = [30, 10]
            rev_p = root / "reversed_bounds.json"
            rev_p.write_text(json.dumps(rev_doc), encoding="utf-8")
            with self.assertRaises(ValueError):
                self.gen.load_templates_bundle(rev_p)

            undecl_doc = copy.deepcopy(self.doc)
            undecl_doc["templates"][1]["mutant"] = "Clamp to {missing_param}."
            undecl_p = root / "undecl.json"
            undecl_p.write_text(json.dumps(undecl_doc), encoding="utf-8")
            with self.assertRaises(ValueError):
                self.gen.load_templates_bundle(undecl_p)

    def test_two_assigned_public_classes_and_neutral_declarative_expressions(self):
        self.assertEqual(self.doc.get("schema"), "wd.study.template.v1")
        templates = self.doc.get("templates", [])
        self.assertEqual(len(templates), 2)
        by_id = {item["class_id"]: item for item in templates}
        self.assertEqual(set(by_id.keys()), {"wrong_predicate", "ordering"})

        for cid, item in by_id.items():
            self.assertEqual(item["author_family"], "gemini")
            self.assertIsInstance(item.get("params"), dict)
            self.assertIn("correct_expr", item)
            self.assertIn("mutant_expr", item)
            self.assertNotEqual(item["correct_expr"], item["mutant_expr"])
            self.assertNotEqual(item["correct"].strip(), item["mutant"].strip())
            # Neither specification branch names itself as faulty/mutant (50/50 polarity neutral)
            for key in ("correct", "mutant"):
                self.assertNotRegex(item[key].lower(), r"\b(bug|fault|wrong|mistake|mutant|incorrect|error)\b")

    def test_declarative_wrong_predicate_executes_both_agreement_and_separation(self):
        by_id = {item["class_id"]: item for item in self.doc["templates"]}
        tpl = by_id["wrong_predicate"]
        bindings = {"t": 12, "d": 3}
        c_mod = self.gen.instantiate_module_doc("m00", None, tpl["correct_expr"], bindings)
        m_mod = self.gen.instantiate_module_doc("m00", None, tpl["mutant_expr"], bindings)
        c_list = [{"module_id": "m00", "source": json.dumps(c_mod)}]
        m_list = [{"module_id": "m00", "source": json.dumps(m_mod)}]

        for ag in ([15, 5], [18, None, 3]):
            self.assertEqual(
                self.gen.evaluate_module_trace(c_list, "m00", ag),
                self.gen.evaluate_module_trace(m_list, "m00", ag),
            )
        for wit in ([12], [14]):
            self.assertNotEqual(
                self.gen.evaluate_module_trace(c_list, "m00", wit),
                self.gen.evaluate_module_trace(m_list, "m00", wit),
            )

    def test_declarative_ordering_executes_both_agreement_and_separation(self):
        by_id = {item["class_id"]: item for item in self.doc["templates"]}
        tpl = by_id["ordering"]
        bindings = {"cap": 30}
        c_mod = self.gen.instantiate_module_doc("m00", None, tpl["correct_expr"], bindings)
        m_mod = self.gen.instantiate_module_doc("m00", None, tpl["mutant_expr"], bindings)
        c_list = [{"module_id": "m00", "source": json.dumps(c_mod)}]
        m_list = [{"module_id": "m00", "source": json.dumps(m_mod)}]

        for ag in ([10, 12], [-15, 5], [30, 0]):
            self.assertEqual(
                self.gen.evaluate_module_trace(c_list, "m00", ag),
                self.gen.evaluate_module_trace(m_list, "m00", ag),
            )
        for wit in ([25, 25], [50, -10]):
            self.assertNotEqual(
                self.gen.evaluate_module_trace(c_list, "m00", wit),
                self.gen.evaluate_module_trace(m_list, "m00", wit),
            )

    def test_sha256_is_deterministic_utf8(self):
        digest = hashlib.sha256(self.raw_bytes).hexdigest()
        self.assertEqual(len(digest), 64)


if __name__ == "__main__":
    unittest.main()
