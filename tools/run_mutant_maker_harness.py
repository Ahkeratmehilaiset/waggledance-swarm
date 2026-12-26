# SPDX-License-Identifier: BUSL-1.1
"""Generate synthetic mutation fixtures from a fixed catalog.

Run with --example gate_example --max-pairs 2. JSON includes the witnesses
and answers for local verification. Neither the JSON nor the source pairs
are suitable for blind use. The original fixture repeats across pairs.
The key is a reproducibility digest, not a secret. Checks cover only the
catalog vectors.
"""
from __future__ import annotations

import argparse
import ast
import operator
import hashlib
import json
import random
from typing import Any, Mapping, NamedTuple, Sequence


class MutantPair(NamedTuple):
    pair_id: str
    kind: str
    lineno: int
    mutant_source: str
    clean_twin_source: str
    witness_args: tuple[Any, ...]
    original_output: Any
    mutant_output: Any
    key_sha256: str


# Explicit fixed internal example catalog (no arbitrary user/foreign code execution)
FIXED_EXAMPLES: dict[str, tuple[str, str, list[tuple[Any, ...]]]] = {
    "gate_example": (
        "def gate(x, flag, active):\n"
        "    if flag is True and not active:\n"
        "        return 'blocked'\n"
        "    if x < 10:\n"
        "        return 'small'\n"
        "    return 'large'\n",
        "gate",
        [(5, True, False), (5, 1, False), (10, False, True), (15, True, True), (15, False, False)],
    ),
    "equiv_example": (
        "def constant_zero(x):\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return 0\n",
        "constant_zero",
        [(-1,), (0,), (1,)],
    ),
}

_CMP_FLIPS = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Is: ast.Eq,
    ast.IsNot: ast.NotEq,
}

_BOOL_FLIPS = {
    ast.And: ast.Or,
    ast.Or: ast.And,
}


_COMPARE = {
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}


def _safe_eval_expr(node: ast.AST, env: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id not in env:
            raise ValueError(f"unknown name {node.id!r}")
        return env[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return not _safe_eval_expr(node.operand, env)
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            val: Any = True
            for v in node.values:
                val = _safe_eval_expr(v, env)
                if not val:
                    return val
            return val
        if isinstance(node.op, ast.Or):
            val = False
            for v in node.values:
                val = _safe_eval_expr(v, env)
                if val:
                    return val
            return val
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
        a = _safe_eval_expr(node.left, env)
        b = _safe_eval_expr(node.comparators[0], env)
        compare = _COMPARE.get(type(node.ops[0]))
        if compare:
            return compare(a, b)
    raise ValueError(f"disallowed AST expr: {type(node).__name__}")


def _safe_run_stmts(stmts: Sequence[ast.stmt], env: Mapping[str, Any]) -> tuple[bool, Any]:
    for st in stmts:
        if isinstance(st, ast.Pass):
            continue
        if isinstance(st, ast.Return):
            return (True, None if st.value is None else _safe_eval_expr(st.value, env))
        if isinstance(st, ast.If):
            branch = st.body if _safe_eval_expr(st.test, env) else st.orelse
            ret, val = _safe_run_stmts(branch, env)
            if ret:
                return (True, val)
            continue
        raise ValueError(f"disallowed AST stmt: {type(st).__name__}")
    return (False, None)


def safe_eval_pure_function(source: str, func_name: str, args: tuple[Any, ...]) -> tuple[str, Any]:
    """Evaluate a pure AST-subset function without exec() or eval()."""
    tree = ast.parse(source)
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef) or tree.body[0].name != func_name:
        raise ValueError("source must contain exactly one matching FunctionDef")
    fn = tree.body[0]
    if (fn.decorator_list or fn.returns or fn.args.defaults or fn.args.kwonlyargs
            or fn.args.vararg or fn.args.kwarg or fn.args.posonlyargs
            or any(a.annotation for a in fn.args.args)):
        raise ValueError("unsupported function signature")
    params = [a.arg for a in fn.args.args]
    if len(params) != len(args):
        raise ValueError("argument count mismatch")
    env = dict(zip(params, args))
    _, val = _safe_run_stmts(fn.body, env)
    return ("ok", val)


def _find_sites(tree: ast.AST) -> list[tuple[str, int, int]]:
    sites: list[tuple[str, int, int]] = []
    for idx, node in enumerate(ast.walk(tree)):
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _CMP_FLIPS:
            sites.append(("cmp_flip", idx, getattr(node, "lineno", 0)))
        elif isinstance(node, ast.BoolOp) and type(node.op) in _BOOL_FLIPS:
            sites.append(("bool_flip", idx, getattr(node, "lineno", 0)))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            sites.append(("drop_not", idx, getattr(node, "lineno", 0)))
    return sites


def _apply_mutation(source: str, kind: str, target_idx: int) -> str:
    tree = ast.parse(source)
    nodes = list(ast.walk(tree))
    target = nodes[target_idx]
    if kind == "cmp_flip" and isinstance(target, ast.Compare):
        target.ops[0] = _CMP_FLIPS[type(target.ops[0])]()
    elif kind == "bool_flip" and isinstance(target, ast.BoolOp):
        target.op = _BOOL_FLIPS[type(target.op)]()
    elif kind == "drop_not" and isinstance(target, ast.UnaryOp):
        for parent in ast.walk(tree):
            for field, val in ast.iter_fields(parent):
                if val is target:
                    setattr(parent, field, target.operand)
                elif isinstance(val, list):
                    for i, item in enumerate(val):
                        if item is target:
                            val[i] = target.operand
    else:
        raise ValueError(f"unsupported site {kind}")
    ast.fix_missing_locations(tree)
    return ast.unparse(tree) + "\n"


def make_verified_mutant_pairs_for_example(
    example_name: str,
    *,
    seed: int = 20261223,
    max_pairs: int = 5,
) -> list[MutantPair]:
    """Generate verified mutant+clean-twin pairs strictly from FIXED_EXAMPLES (zero exec/eval)."""
    if type(max_pairs) is not int or max_pairs < 1:
        raise ValueError("max_pairs must be positive")
    if example_name not in FIXED_EXAMPLES:
        raise KeyError(f"unknown fixed example: {example_name!r}")
    source, func_name, vectors = FIXED_EXAMPLES[example_name]
    tree = ast.parse(source)
    sites = _find_sites(tree)
    rng = random.Random(seed)
    rng.shuffle(sites)

    orig_outs = [safe_eval_pure_function(source, func_name, v) for v in vectors]
    twin_src = ast.unparse(tree) + "\n"
    if [safe_eval_pure_function(twin_src, func_name, v) for v in vectors] != orig_outs:
        raise ValueError("invalid clean twin")
    pairs: list[MutantPair] = []
    for kind, idx, lineno in sites:
        if len(pairs) >= max_pairs:
            break
        mut_src = _apply_mutation(source, kind, idx)
        if mut_src == twin_src:
            continue
        witness = None
        for v, orig_o in zip(vectors, orig_outs):
            mut_o = safe_eval_pure_function(mut_src, func_name, v)
            if mut_o != orig_o:
                witness = (v, orig_o, mut_o)
                break
        if witness is None:
            continue
        pid = f"m{len(pairs) + 1}"
        key_payload = json.dumps({
            "pair_id": pid,
            "mutant_sha256": hashlib.sha256(mut_src.encode("utf-8")).hexdigest(),
            "twin_sha256": hashlib.sha256(twin_src.encode("utf-8")).hexdigest(),
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")
        pairs.append(MutantPair(
            pair_id=pid, kind=kind, lineno=lineno,
            mutant_source=mut_src, clean_twin_source=twin_src,
            witness_args=witness[0], original_output=witness[1], mutant_output=witness[2],
            key_sha256=hashlib.sha256(key_payload).hexdigest(),
        ))
    return pairs


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--example", choices=sorted(FIXED_EXAMPLES), default="gate_example")
    parser.add_argument("--seed", type=int, default=20261223)
    parser.add_argument("--max-pairs", type=int, default=5)
    args = parser.parse_args(argv)
    if args.max_pairs < 1:
        parser.error("--max-pairs must be positive")
    pairs = make_verified_mutant_pairs_for_example(args.example, seed=args.seed, max_pairs=args.max_pairs)
    print(json.dumps({"synthetic_only": True, "example": args.example,
                      "warning": "Do not use the JSON or source pairs for blind evaluation.",
                      "pairs": [p._asdict() for p in pairs]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
