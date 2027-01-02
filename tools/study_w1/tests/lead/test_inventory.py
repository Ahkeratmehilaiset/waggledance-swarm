"""Offline byte inventory and family stratification checks for Study-W1."""
import ast
import hashlib
import json
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
PLAN = "BBC963A9CF78729A751841728D5736F65B6764E39E3FCD10EE4ACBA156537344"
FAMILIES = {
    "codex-tools-1": "codex",
    "fable-5": "claude",
    "grok-build-1": "grok",
    "gemini-build-1": "gemini",
}
TOOLS = {
    "wd_study_meter", "wd_meter_claude", "wd_meter_grok", "wd_meter_gemini",
    "wd_study_isolation_canary", "wd_study_runner", "wd_study_gen_i1", "wd_study_scorer",
}
SCHEMAS = ("public_task", "private_oracle", "meter_row", "submission", "template")
TEMPLATES = "templates/combined-2b.json"
REQUIRED = {
    "time-policy.json",
    "STUDY-PROTOCOL-v1.md", "OPERATOR-RUN-SHEET.md", ".gitattributes", TEMPLATES, "tests/fable-5/unknown-run-cost.txt",
    *(f"{name}.py" for name in TOOLS),
    *(f"schemas/{name}.schema.json" for name in SCHEMAS),
    *(f"templates/{name}.json" for name in FAMILIES),
}


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def invalid(value):
    raise ValueError(value)


def encode(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique,
                      parse_constant=invalid)


def combine(root):
    rows = []
    for lane, family in FAMILIES.items():
        doc = read(root / "templates" / (lane + ".json"))
        pair = doc["templates"]
        if doc["schema"] != "wd.study.template.v1" or len(pair) != 2:
            raise ValueError(lane)
        if any(row["author_family"] != family for row in pair):
            raise ValueError(family)
        rows.extend(pair)
    if len({row["class_id"] for row in rows}) != 8:
        raise ValueError("duplicate class")
    return {"schema": "wd.study.template.v1", "templates": rows}


def validate_time_policy(doc):
    if (not isinstance(doc, dict)
            or set(doc) != {"schema", "grid_ms", "practice_limit_ms"}
            or doc["schema"] != "wd.study.time_policy.v1"
            or type(doc["practice_limit_ms"]) is not int
            or doc["practice_limit_ms"] != 600000
            or doc["grid_ms"] != [300000, 400000, 500000, 600000]
            or any(type(x) is not int for x in doc["grid_ms"])):
        raise ValueError("invalid time-policy.json")


def inventory(root):
    hashes = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError(name)
        if path.is_dir() or name == "MANIFEST-S0.json":
            continue
        if path.parent.name == "__pycache__" and path.suffix == ".pyc":
            continue
        if not path.is_file() or not (name in REQUIRED or (
                name.startswith("tests/") and path.suffix in {".py", ".json", ".jsonl"})):
            raise ValueError(name)
        data = path.read_bytes()
        if path.suffix == ".json":
            parsed = json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                                parse_constant=invalid)
            if name == "time-policy.json":
                validate_time_policy(parsed)
        if path.suffix == ".py":
            allowed = set(sys.stdlib_module_names)
            if name.startswith("tests/"):
                allowed.update(TOOLS | {"make_fixtures", "test_wd_meter_gemini", "w1_reference", "unknown_run_cost", "test_wd_study_gen_i1"})
            for node in ast.walk(ast.parse(data, filename=name)):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module if not node.level else ""]
                else:
                    continue
                if any((m or "").split(".")[0] not in allowed for m in modules):
                    raise ValueError((name, modules))
        hashes[name] = hashlib.sha256(data).hexdigest()
    missing = REQUIRED - hashes.keys()
    if missing:
        raise ValueError(sorted(missing))
    if (root / TEMPLATES).read_bytes() != encode(combine(root)):
        raise ValueError("2b template mismatch")
    for lane in (*FAMILIES, "lead"):
        if not any(n.startswith(f"tests/{lane}/test_") for n in hashes):
            raise ValueError(f"missing tests for {lane}")
    return {"study": "Study-W1", "stage": 0, "plan_sha256": PLAN,
            "B_max_seconds": 600, "template_policy": "2b",
            "templates_sha256": hashes[TEMPLATES], "sha256": hashes}


class FrozenPackage(unittest.TestCase):
    def test_policy_rejects_drift(self):
        doc = read(ROOT / "time-policy.json")
        for change in ({"schema": "v0"}, {"extra": 0}, {"practice_limit_ms": 400000},
                       {"practice_limit_ms": 600000.0}, {"grid_ms": [600000]},
                       {"grid_ms": [300000.0, 400000, 500000, 600000]},
                       {"grid_ms": [400000, 300000, 500000, 600000]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_time_policy({**doc, **change})

    def test_strata(self):
        self.assertEqual((ROOT / TEMPLATES).read_bytes(), encode(combine(ROOT)))

    def test_inventory(self):
        self.assertEqual((ROOT / "MANIFEST-S0.json").read_bytes(), encode(inventory(ROOT)))


if __name__ == "__main__":
    unittest.main()
