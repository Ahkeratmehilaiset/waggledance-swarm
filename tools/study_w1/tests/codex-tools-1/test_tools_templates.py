"""Synthetic contract checks for Tools templates."""
import json
import re
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]


def matches(value, rule, defs):
    """Check only the keyword subset used by the local template contract."""
    unknown = rule.keys() - {
        "$schema", "$defs", "$comment", "$ref", "oneOf", "const", "enum", "type",
        "pattern", "minLength", "items", "minItems", "maxItems", "propertyNames",
        "properties", "required", "additionalProperties",
    }
    if unknown:
        raise AssertionError(unknown)
    if "$ref" in rule:
        return matches(value, defs[rule["$ref"].removeprefix("#/$defs/")], defs)
    if "oneOf" in rule:
        return sum(matches(value, sub, defs) for sub in rule["oneOf"]) == 1
    if "const" in rule:
        return value == rule["const"]
    if "enum" in rule:
        return value in rule["enum"]
    kind = rule["type"]
    if kind == ["integer", "null"]:
        return value is None or type(value) is int
    if kind == "integer":
        return type(value) is int
    if kind == "string":
        return (type(value) is str and len(value) >= rule.get("minLength", 0)
                and ("pattern" not in rule or re.fullmatch(rule["pattern"], value) is not None))
    if kind == "array":
        return (type(value) is list and rule["minItems"] <= len(value) <= rule["maxItems"]
                and all(matches(item, rule["items"], defs) for item in value))
    if kind != "object":
        raise AssertionError(kind)
    if type(value) is not dict or not value.keys() >= set(rule.get("required", [])):
        return False
    for name, item in value.items():
        if "propertyNames" in rule and not matches(name, rule["propertyNames"], defs):
            return False
        sub = rule.get("properties", {}).get(name, rule["additionalProperties"])
        if sub is False or not matches(item, sub, defs):
            return False
    return True


class ToolsTemplates(unittest.TestCase):
    def setUp(self):
        schema = json.loads((ROOT / "schemas/template.schema.json").read_bytes())
        self.schema = schema
        self.bundle = json.loads((ROOT / "templates/codex-tools-1.json").read_bytes())

    def test_strict_nodes(self):
        self.assertTrue(matches(self.bundle, self.schema, self.schema["$defs"]))
        template = self.bundle["templates"][0]
        for bad in (True, {"stream": "inputs"}, {"op": "not", "x": 1},
                    {"param": "Bad"}, {"op": "sum", "items": 1},
                    {"op": "len", "items": {"stream": "inputs", "extra": 0}},
                    {"op": "if", "cond": 1, "then": 2, "else": 3}):
            with self.subTest(bad=bad):
                template["correct_expr"] = bad
                self.assertFalse(matches(self.bundle, self.schema, self.schema["$defs"]))

    def test_examples(self):
        boundary, aggregation = self.bundle["templates"]
        for key, op in (("correct", "ge"), ("mutant", "gt")):
            expr = boundary[key + "_expr"]
            self.assertEqual(expr, {"op": "len", "items": {"op": "filter",
                "items": {"op": "non_null", "items": {"stream": "inputs"}},
                "where": {"op": op, "a": {"var": "x"}, "b": {"param": "threshold"}}}})
            lo, hi = boundary["params"]["threshold"]
            self.assertLessEqual(lo, hi)
            for threshold in range(lo, hi + 1):
                self.assertIn(str(threshold), boundary[key].format(threshold=threshold))
        self.assertEqual(aggregation["correct_expr"], {"op": "sum", "items": {"stream": "inputs"}})
        self.assertEqual(aggregation["mutant_expr"], {"op": "max", "items": {"stream": "inputs"}, "default": 0})
