"""Synthetic check that the two grok expressions agree and also diverge."""
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "templates" / "grok-build-1.json"


def evaluate(expr, inputs, env=None):
    env = {} if env is None else env
    if expr is None or isinstance(expr, int) and not isinstance(expr, bool):
        return expr
    if not isinstance(expr, dict):
        raise ValueError(expr)
    if "var" in expr:
        return env[expr["var"]]
    if expr.get("stream") == "inputs":
        return list(inputs)
    op = expr["op"]
    if op == "non_null":
        return [item for item in evaluate(expr["items"], inputs, env) if item is not None]
    if op == "unique":
        seen = []
        for item in evaluate(expr["items"], inputs, env):
            if item not in seen:
                seen.append(item)
        return seen
    if op == "sum":
        values = [item for item in evaluate(expr["items"], inputs, env) if item is not None]
        return sum(values)
    if op == "is_null":
        return evaluate(expr["x"], inputs, env) is None
    if op == "if":
        branch = expr["then"] if evaluate(expr["cond"], inputs, env) else expr["else"]
        return evaluate(branch, inputs, env)
    if op == "fold":
        acc = evaluate(expr["init"], inputs, env)
        for idx, item in enumerate(evaluate(expr["items"], inputs, env)):
            acc = evaluate(expr["step"], inputs, {**env, "acc": acc, "x": item, "idx": idx})
        return acc
    raise ValueError(op)


class TemplateSemantics(unittest.TestCase):
    def test_two_public_classes_agree_and_diverge(self):
        doc = json.loads(TEMPLATE.read_text(encoding="utf-8"))
        self.assertEqual(doc["schema"], "wd.study.template.v1")
        rows = {row["class_id"]: row for row in doc["templates"]}
        self.assertEqual(set(rows), {"stale_state", "duplicate_handling"})
        cases = {
            "stale_state": (([4, 4], 4, 4), ([1, 2], 2, 1)),
            "duplicate_handling": (([1, 2], 3, 3), ([1, 1, 2], 3, 4)),
        }
        for class_id, (agree, diverge) in cases.items():
            row = rows[class_id]
            self.assertEqual(row["author_family"], "grok")
            self.assertEqual(row["params"], {})
            inputs, same, _ = agree
            self.assertEqual(evaluate(row["correct_expr"], inputs), same)
            self.assertEqual(evaluate(row["mutant_expr"], inputs), same)
            inputs, correct, mutant = diverge
            self.assertEqual(evaluate(row["correct_expr"], inputs), correct)
            self.assertEqual(evaluate(row["mutant_expr"], inputs), mutant)
            self.assertNotEqual(correct, mutant)


if __name__ == "__main__":
    unittest.main()
