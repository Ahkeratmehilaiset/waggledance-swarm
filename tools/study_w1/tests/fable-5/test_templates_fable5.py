"""Synthetic only. Checks templates/fable-5.json against the template form.

The form is restated here by hand (standard library has no schema validator);
when the frozen template.schema.json sits beside this bundle it is read too and
the two are compared, so a later schema change cannot pass unnoticed.

Run:  python -I -B tests/fable-5/test_templates_fable5.py
"""
import json
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
PATH = os.path.join(ROOT, "templates", "fable-5.json")
KEYS = ["class_id", "author_family", "description", "correct", "mutant"]
FAMILIES = ["codex", "claude", "gemini", "grok", "external"]


def no_duplicate_keys(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("same key twice: " + key)
        seen[key] = value
    return seen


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
            for key in KEYS:
                self.assertIsInstance(t[key], str)
                self.assertTrue(t[key].strip(), key)
            self.assertIn(t["author_family"], FAMILIES)
            self.assertRegex(t["class_id"], r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")

    def test_the_two_assigned_classes_and_the_author_tag(self):
        got = [(t["class_id"], t["author_family"]) for t in self.data["templates"]]
        self.assertEqual(got, [("missing_value", "claude"), ("unit_conversion", "claude")])

    def test_mutant_differs_from_correct(self):
        for t in self.data["templates"]:
            self.assertNotEqual(t["correct"], t["mutant"])

    def test_text_is_descriptive_only(self):
        # correct and mutant are descriptions for the generator author, never run as code.
        for t in self.data["templates"]:
            for key in ("description", "correct", "mutant"):
                text = t[key]
                self.assertNotRegex(text, r"[{}\\`;=]|__|\bimport\b|\beval\b|\bexec\b|\blambda\b|\bdef\b")
                self.assertTrue(all(32 <= ord(c) < 127 for c in text))
                self.assertLessEqual(len(text), 200)

    def test_file_is_plain_ascii_with_unix_line_ends(self):
        self.assertTrue(all(b < 128 for b in self.raw))
        self.assertNotIn(b"\r", self.raw)
        self.assertTrue(self.raw.endswith(b"}\n"))

    def test_agrees_with_frozen_schema_when_present(self):
        candidates = [os.path.join(ROOT, "schemas", "template.schema.json"),
                      os.path.join(os.path.dirname(ROOT), "schemas", "template.schema.json")]
        found = [p for p in candidates if os.path.isfile(p)]
        if not found:
            self.skipTest("frozen template.schema.json is not beside this bundle yet")
        with open(found[0], encoding="utf-8") as f:
            schema = json.load(f)
        item = schema["properties"]["templates"]["items"]
        self.assertEqual(schema["properties"]["schema"]["const"], self.data["schema"])
        self.assertEqual(sorted(item["required"]), sorted(KEYS))
        self.assertEqual(sorted(item["properties"]), sorted(KEYS))
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(item["properties"]["author_family"]["enum"], FAMILIES)
        low = schema["properties"]["templates"]["minItems"]
        high = schema["properties"]["templates"]["maxItems"]
        self.assertTrue(low <= len(self.data["templates"]) <= high)


if __name__ == "__main__":
    unittest.main(verbosity=1)
