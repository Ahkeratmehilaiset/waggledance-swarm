"""Synthetic only. Checks templates/fable-5.json against the declarative template form.

The form (Gemini's contract of 2026-12-27 13:12:52Z) is restated here by hand,
and the two expressions of each class are evaluated by a small evaluator
written for this test alone, covering only the operations this file uses. It
checks what the generator needs from a class: for every allowed parameter
value there are inputs on which the two versions agree (so public examples
exist that give nothing away) and inputs on which they differ (so a witness
exists).

Both sentences of a class must read as a complete specification, because the
generator shows either one as the public specification with equal chance; a
module is faulty only when its code does not match the sentence shown.

When the schema file sits beside this bundle (or its path is given in the
environment variable W1_TEMPLATE_SCHEMA) the file is checked against it with a
small validator written here for the schema words that file uses.

Run:  python -I -B tests/fable-5/test_templates_fable5.py
"""
import itertools
import json
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
PATH = os.path.join(ROOT, "templates", "fable-5.json")
KEYS = ["class_id", "author_family", "description", "params", "correct", "mutant", "correct_expr", "mutant_expr"]
FAMILIES = ["codex", "claude", "gemini", "grok", "external"]
NAME = r"^[a-z][a-z0-9_]*$"


def no_duplicate_keys(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("same key twice: " + key)
        seen[key] = value
    return seen


def evaluate(expr, inputs, params, x=None):
    """Only the operations templates/fable-5.json uses. Anything else is an error."""
    if expr is None or (isinstance(expr, int) and not isinstance(expr, bool)):
        return expr
    if not isinstance(expr, dict):
        raise ValueError("not an expression: %r" % (expr,))
    if set(expr) == {"param"}:
        return params[expr["param"]]
    if set(expr) == {"var"}:
        if expr["var"] != "x":
            raise ValueError("variable not used by this file: " + expr["var"])
        return x
    if set(expr) == {"stream"}:
        if expr["stream"] != "inputs":
            raise ValueError("unknown stream")
        return list(inputs)
    op = expr.get("op")
    if op == "non_null" and set(expr) == {"op", "items"}:
        return [v for v in evaluate(expr["items"], inputs, params, x) if v is not None]
    if op == "len" and set(expr) == {"op", "items"}:
        return len(evaluate(expr["items"], inputs, params, x))
    if op == "sum" and set(expr) == {"op", "items"}:
        return sum(v for v in evaluate(expr["items"], inputs, params, x) if v is not None)
    if op == "map" and set(expr) == {"op", "items", "expr"}:
        return [evaluate(expr["expr"], inputs, params, v) for v in evaluate(expr["items"], inputs, params, x)]
    if op in ("mul", "floordiv") and set(expr) == {"op", "a", "b"}:
        a = evaluate(expr["a"], inputs, params, x)
        b = evaluate(expr["b"], inputs, params, x)
        if a is None or b is None:
            return None
        if op == "mul":
            return a * b
        return None if b == 0 else a // b
    raise ValueError("operation not used by this file: %r" % (expr,))


def param_names(expr):
    if isinstance(expr, dict):
        if set(expr) == {"param"}:
            yield expr["param"]
        for value in expr.values():
            yield from param_names(value)


def small_inputs():
    values = [None, -3, -1, 0, 1, 2, 3, 5, 6]
    for n in (1, 2, 3):
        yield from itertools.product(values, repeat=n)


class TemplateFile(unittest.TestCase):
    def setUp(self):
        with open(PATH, "rb") as f:
            self.raw = f.read()
        self.data = json.loads(self.raw.decode("utf-8"), object_pairs_hook=no_duplicate_keys)

    def test_form(self):
        self.assertEqual(sorted(self.data), ["schema", "templates"])
        self.assertEqual(self.data["schema"], "wd.study.template.v1")
        self.assertEqual(len(self.data["templates"]), 2)
        for t in self.data["templates"]:
            self.assertEqual(sorted(t), sorted(KEYS))
            for key in ("class_id", "author_family", "description", "correct", "mutant"):
                self.assertIsInstance(t[key], str)
                self.assertTrue(t[key].strip(), key)
            self.assertIn(t["author_family"], FAMILIES)
            self.assertRegex(t["class_id"], NAME)
            self.assertIsInstance(t["params"], dict)
            for name, bounds in t["params"].items():
                self.assertRegex(name, NAME)
                self.assertEqual(len(bounds), 2)
                for b in bounds:
                    self.assertTrue(isinstance(b, int) and not isinstance(b, bool))
                self.assertLessEqual(bounds[0], bounds[1])

    def test_the_two_assigned_classes_and_the_author_tag(self):
        got = [(t["class_id"], t["author_family"]) for t in self.data["templates"]]
        self.assertEqual(got, [("missing_value", "claude"), ("unit_conversion", "claude")])

    def test_sentences_and_expressions_use_exactly_the_declared_parameters(self):
        for t in self.data["templates"]:
            declared = set(t["params"])
            for key in ("correct", "mutant"):
                self.assertEqual(set(re.findall(r"\{([^{}]*)\}", t[key])), declared, (t["class_id"], key))
            for key in ("correct_expr", "mutant_expr"):
                self.assertEqual(set(param_names(t[key])), declared, (t["class_id"], key))
            self.assertNotIn("{", t["description"])

    def test_sentences_are_plain_text(self):
        for t in self.data["templates"]:
            self.assertNotEqual(t["correct"], t["mutant"])
            for key in ("description", "correct", "mutant"):
                text = t[key]
                self.assertNotRegex(text, r"[\\`;=]|__|\bimport\b|\beval\b|\bexec\b|\blambda\b|\bdef\b")
                self.assertTrue(all(32 <= ord(c) < 127 for c in text))
                self.assertLessEqual(len(text), 240)

    def test_neither_sentence_names_itself_as_the_wrong_one(self):
        # Either sentence may be shown as the public specification.
        for t in self.data["templates"]:
            for key in ("correct", "mutant"):
                self.assertNotRegex(t[key].lower(), r"\b(bug|fault|wrong|mistake|mutant|incorrect|error)\b")

    def test_for_every_parameter_value_the_versions_agree_somewhere_and_differ_somewhere(self):
        for t in self.data["templates"]:
            names = sorted(t["params"])
            ranges = [range(t["params"][n][0], t["params"][n][1] + 1) for n in names]
            for combo in itertools.product(*ranges):
                params = dict(zip(names, combo))
                agree = differ = 0
                for inputs in small_inputs():
                    a = evaluate(t["correct_expr"], inputs, params)
                    b = evaluate(t["mutant_expr"], inputs, params)
                    for v in (a, b):
                        self.assertTrue(v is None or (isinstance(v, int) and not isinstance(v, bool)))
                    if a == b:
                        agree += 1
                    else:
                        differ += 1
                self.assertGreater(agree, 0, (t["class_id"], params))
                self.assertGreater(differ, 0, (t["class_id"], params))

    def test_hand_worked_values(self):
        mv, uc = self.data["templates"]
        self.assertEqual(evaluate(mv["correct_expr"], [6, None], {"scale": 1}), 6)
        self.assertEqual(evaluate(mv["mutant_expr"], [6, None], {"scale": 1}), 3)
        self.assertIsNone(evaluate(mv["correct_expr"], [None, None], {"scale": 4}))
        self.assertEqual(evaluate(mv["mutant_expr"], [None, None], {"scale": 4}), 0)
        self.assertEqual(evaluate(mv["correct_expr"], [2, 5], {"scale": 3}), 10)
        self.assertEqual(evaluate(mv["mutant_expr"], [2, 5], {"scale": 3}), 10)
        self.assertEqual(evaluate(uc["correct_expr"], [1, 1], {"per": 2}), 0)
        self.assertEqual(evaluate(uc["mutant_expr"], [1, 1], {"per": 2}), 1)
        self.assertEqual(evaluate(uc["correct_expr"], [4, None, 6], {"per": 2}), 5)
        self.assertEqual(evaluate(uc["mutant_expr"], [4, None, 6], {"per": 2}), 5)
        self.assertEqual(evaluate(uc["correct_expr"], [-1, 5], {"per": 3}), 0)
        self.assertEqual(evaluate(uc["mutant_expr"], [-1, 5], {"per": 3}), 1)

    def test_file_is_plain_ascii_with_unix_line_ends(self):
        self.assertTrue(all(b < 128 for b in self.raw))
        self.assertNotIn(b"\r", self.raw)
        self.assertTrue(self.raw.endswith(b"}\n"))

    def test_agrees_with_schema_file_when_it_has_the_new_form(self):
        path = os.environ.get("W1_TEMPLATE_SCHEMA") or os.path.join(ROOT, "schemas", "template.schema.json")
        if not os.path.isfile(path):
            self.skipTest("template.schema.json is not beside this bundle yet")
        with open(path, encoding="utf-8") as f:
            schema = json.load(f)
        item = schema["properties"]["templates"]["items"]
        if "correct_expr" not in item["properties"]:
            self.skipTest("template.schema.json beside this bundle still has the older form")
        self.assertEqual(sorted(item["required"]), sorted(KEYS))
        self.assertEqual(item["properties"]["author_family"]["enum"], FAMILIES)
        self.assertEqual(schema_errors(schema, self.data, schema), [])

    def test_the_small_validator_refuses_wrong_files(self):
        path = os.environ.get("W1_TEMPLATE_SCHEMA") or os.path.join(ROOT, "schemas", "template.schema.json")
        if not os.path.isfile(path):
            self.skipTest("template.schema.json is not beside this bundle yet")
        with open(path, encoding="utf-8") as f:
            schema = json.load(f)
        if "correct_expr" not in schema["properties"]["templates"]["items"]["properties"]:
            self.skipTest("template.schema.json beside this bundle still has the older form")

        def broken(change):
            data = json.loads(self.raw.decode("utf-8"))
            change(data)
            return schema_errors(schema, data, schema)

        def unknown_op(d):
            d["templates"][0]["correct_expr"]["op"] = "power"

        def extra_key(d):
            d["templates"][0]["note"] = "x"

        def list_where_scalar_is_needed(d):
            d["templates"][0]["mutant_expr"] = {"stream": "inputs"}

        def text_as_expression(d):
            d["templates"][1]["correct_expr"] = "sum(inputs) // per"

        def three_bounds(d):
            d["templates"][0]["params"]["scale"] = [1, 2, 3]

        def one_template(d):
            del d["templates"][1]

        for change in (unknown_op, extra_key, list_where_scalar_is_needed, text_as_expression, three_bounds, one_template):
            self.assertNotEqual(broken(change), [], change.__name__)


def schema_errors(schema, value, root, where="$"):
    """The JSON Schema words template.schema.json uses, and no others."""
    known = {"$schema", "$comment", "$defs", "$ref", "type", "const", "enum", "pattern", "minLength",
             "properties", "required", "additionalProperties", "propertyNames", "items", "minItems",
             "maxItems", "oneOf"}
    unknown = set(schema) - known
    if unknown:
        return ["%s: schema word not handled by this test: %s" % (where, sorted(unknown))]
    if "$ref" in schema:
        target = root
        for part in schema["$ref"].lstrip("#/").split("/"):
            target = target[part]
        return schema_errors(target, value, root, where)
    errors = []
    names = {"object": dict, "array": list, "string": str, "null": type(None)}
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        ok = False
        for kind in kinds:
            if kind == "integer":
                ok = ok or (isinstance(value, int) and not isinstance(value, bool))
            else:
                ok = ok or isinstance(value, names[kind])
        if not ok:
            return ["%s: not of type %s" % (where, kinds)]
    if "const" in schema and value != schema["const"]:
        errors.append("%s: not %r" % (where, schema["const"]))
    if "enum" in schema and value not in schema["enum"]:
        errors.append("%s: not one of %r" % (where, schema["enum"]))
    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append("%s: does not match %s" % (where, schema["pattern"]))
        if len(value) < schema.get("minLength", 0):
            errors.append("%s: too short" % where)
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append("%s: %s is missing" % (where, key))
        for key, item in value.items():
            if "propertyNames" in schema:
                errors += schema_errors(schema["propertyNames"], key, root, where + "." + key + "(name)")
            if key in props:
                errors += schema_errors(props[key], item, root, where + "." + key)
            elif schema.get("additionalProperties") is False:
                errors.append("%s: key %s is not allowed" % (where, key))
            elif isinstance(schema.get("additionalProperties"), dict):
                errors += schema_errors(schema["additionalProperties"], item, root, where + "." + key)
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            errors.append("%s: wrong number of items" % where)
        if "items" in schema:
            for i, item in enumerate(value):
                errors += schema_errors(schema["items"], item, root, "%s[%d]" % (where, i))
    if "oneOf" in schema:
        fits = sum(1 for option in schema["oneOf"] if not schema_errors(option, value, root, where))
        if fits != 1:
            errors.append("%s: fits %d of the allowed forms, must fit exactly 1" % (where, fits))
    return errors


if __name__ == "__main__":
    unittest.main(verbosity=1)
