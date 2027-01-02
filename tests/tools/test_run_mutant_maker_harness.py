# SPDX-License-Identifier: BUSL-1.1
"""Fixed mutation catalog tests."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools import run_mutant_maker_harness as mutant_maker


def test_mutant_maker_contains_zero_exec_or_eval_calls() -> None:
    src = Path(mutant_maker.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {"exec", "eval", "compile", "__import__"}
    found = [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in forbidden
    ]
    assert found == []


def test_generates_verified_mutants_and_clean_twins_deterministically() -> None:
    p1 = mutant_maker.make_verified_mutant_pairs_for_example("gate_example", seed=42, max_pairs=5)
    p2 = mutant_maker.make_verified_mutant_pairs_for_example("gate_example", seed=42, max_pairs=5)
    assert len(p1) >= 3
    assert [x.key_sha256 for x in p1] == [x.key_sha256 for x in p2]
    assert any(x.kind == "cmp_flip" and x.witness_args == (5, 1, False) for x in p1)


def test_drops_equivalent_mutants_and_rejects_unknown_or_unsafe_ast() -> None:
    assert mutant_maker.make_verified_mutant_pairs_for_example("equiv_example", seed=1) == []
    with pytest.raises(KeyError):
        mutant_maker.make_verified_mutant_pairs_for_example("not_in_catalog")
    with pytest.raises(ValueError):
        mutant_maker.safe_eval_pure_function("def bad(x):\n    import os\n    return x\n", "bad", (1,))


def test_catalog_cli_has_no_source_input():
    command = [sys.executable, mutant_maker.__file__, "--example", "gate_example", "--max-pairs", "1"]
    data = json.loads(subprocess.check_output(command, text=True))
    assert data["synthetic_only"] is True
    assert len(data["pairs"]) == 1
    assert "blind" in data["warning"]
    pair = data["pairs"][0]
    assert pair["kind"] not in pair["pair_id"]
    assert "pass" not in pair["mutant_source"] + pair["clean_twin_source"]
    bad = subprocess.run(command + ["--example", "bad.py"], capture_output=True)
    assert bad.returncode == 2 and not bad.stdout


def test_reject_invalid_limits_and_unsupported_function_shape():
    with pytest.raises(ValueError):
        mutant_maker.make_verified_mutant_pairs_for_example("gate_example", max_pairs=-1)
    with pytest.raises(ValueError):
        mutant_maker.safe_eval_pure_function("def x(a=f()): return 1", "x", (1,))
