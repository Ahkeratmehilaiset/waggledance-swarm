"""Study-W1 Stage-0 seeded I1 task and leak-screen generator (`wd_study_gen_i1.py`).

Pure Python 3 standard library only (zero repository imports, zero dynamic code execution).
Wave-3 declarative template execution and plan-fidelity invariants:
- Executes loaded `wd.study.template.v1` declarative JSON expression ASTs directly (`correct_expr`
  and `mutant_expr`) with zero `class_id` dispatch, so external `2a` template swaps execute new
  semantics with zero code edits and zero sidecars.
- Balanced 50/50 specification polarity across both clean and faulty modules: each module draws
  which branch is specification (`correct` vs `mutant`), eliminating any source-only fault marker.
- Exports both `evaluate_module_trace(modules, target_module_id, inputs)` and public discrepancy
  replay `replay_public_trace(public_task, trace)` for `A4` Pass-1 -> Pass-2 runner handoff.
- Places `Regime L` oracle witnesses on the terminal chain module `m{M-1}` with distinct inputs
  per planted fault, while recording the faulty upstream stage in `target_module_id`.
- Synthesizes the `n = 128` 1-of-8 equiprobable half-prompt leak screen and `128` full-prompt
  positive controls directly from instantiated declarative template modules.
- Rejects equal, ancestor, or descendant `tasks_out` / `key_out` paths in both directions and
  refuses pre-existing output directories BEFORE writing; CLI accepts seed via file/stdin only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import random
import string
import sys
from typing import Any


MODULE_COUNTS_POOL = (5, 6, 7, 8, 9, 10, 11)  # M in [5..11], never 4
ALLOWED_FAMILIES = frozenset({"codex", "claude", "gemini", "grok", "external"})
MAX_ABS_INT = 10**30


def _is_valid_ident(text: Any) -> bool:
    if not isinstance(text, str) or not text:
        return False
    if not ("a" <= text[0] <= "z"):
        return False
    return all(("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "_" for ch in text)


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_int_or_none(val: Any) -> bool:
    return val is None or _is_strict_int(val)


def _check_magnitude(val: int | None) -> int | None:
    if val is not None and abs(val) > MAX_ABS_INT:
        raise ValueError("Integer magnitude exceeded safe declarative interpreter bound")
    return val


def _is_sha256_hex(text: Any) -> bool:
    if not isinstance(text, str) or len(text.strip()) != 64:
        return False
    low = text.strip().lower()
    return all(c in "0123456789abcdef" for c in low)


def _validate_disjoint_fresh_dirs(tasks_out: Path | str, key_out: Path | str) -> tuple[Path, Path]:
    tasks_raw = Path(tasks_out)
    key_raw = Path(key_out)
    if tasks_raw.is_symlink() or key_raw.is_symlink():
        raise ValueError("tasks_out and key_out must not be symbolic links")

    tasks_root = tasks_raw.resolve()
    key_root = key_raw.resolve()

    if (
        tasks_root == key_root
        or tasks_root.is_relative_to(key_root)
        or key_root.is_relative_to(tasks_root)
    ):
        raise ValueError("tasks_out and key_out must not be equal, ancestor, or descendant paths")

    if tasks_root.exists():
        raise FileExistsError(f"tasks_out must be a fresh non-existent directory: {tasks_root}")
    if key_root.exists():
        raise FileExistsError(f"key_out must be a fresh non-existent directory: {key_root}")

    return tasks_root, key_root


def validate_expr_ast(
    node: Any,
    *,
    role: str = "scalar",
    allowed_params: set[str] | None = None,
    bound_vars: frozenset[str] = frozenset({"upstream"}),
    seen_params: set[str] | None = None,
) -> None:
    """Statically type-checks a declarative template/module AST (`scalar`, `list`, or `bool`)."""
    if role == "scalar":
        if node is None or _is_strict_int(node):
            return
        if not isinstance(node, dict):
            raise ValueError(f"Invalid scalar AST node: {node!r}")

        keys = set(node.keys())
        if keys == {"param"}:
            pname = node["param"]
            if not _is_valid_ident(pname):
                raise ValueError(f"Invalid param identifier: {pname!r}")
            if allowed_params is None:
                raise ValueError(f"Unsubstituted param {pname!r} not permitted in concrete module AST")
            if pname not in allowed_params:
                raise ValueError(f"Undeclared param {pname!r} referenced in expression")
            if seen_params is not None:
                seen_params.add(pname)
            return

        if keys == {"var"}:
            vname = node["var"]
            if vname not in ("x", "acc", "idx", "upstream"):
                raise ValueError(f"Unknown variable {vname!r}")
            if vname not in bound_vars:
                raise ValueError(f"Variable {vname!r} is unbound in current expression scope")
            return

        op = node.get("op")
        if op in ("len", "sum") and keys == {"op", "items"}:
            validate_expr_ast(
                node["items"],
                role="list",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return

        if op in ("max", "min") and keys == {"op", "items", "default"}:
            validate_expr_ast(
                node["items"],
                role="list",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["default"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return

        if op == "fold" and keys == {"op", "items", "init", "step"}:
            validate_expr_ast(
                node["items"],
                role="list",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["init"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["step"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars | frozenset({"acc", "x", "idx"}),
                seen_params=seen_params,
            )
            return

        if op in ("neg", "abs") and keys == {"op", "x"}:
            validate_expr_ast(
                node["x"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return

        if op == "coalesce" and keys == {"op", "x", "default"}:
            validate_expr_ast(
                node["x"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["default"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return

        if op in ("add", "sub", "mul", "floordiv", "mod") and keys == {"op", "a", "b"}:
            validate_expr_ast(
                node["a"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["b"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return

        if op == "clamp" and keys == {"op", "x", "lo", "hi"}:
            for k in ("x", "lo", "hi"):
                validate_expr_ast(
                    node[k],
                    role="scalar",
                    allowed_params=allowed_params,
                    bound_vars=bound_vars,
                    seen_params=seen_params,
                )
            return

        if op == "if" and keys == {"op", "cond", "then", "else"}:
            validate_expr_ast(
                node["cond"],
                role="bool",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["then"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["else"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return

        raise ValueError(f"Unsupported scalar AST node: {node!r}")

    if role == "list":
        if not isinstance(node, dict):
            raise ValueError(f"Invalid list AST node: {node!r}")
        keys = set(node.keys())
        if keys == {"stream"} and node.get("stream") == "inputs":
            return
        op = node.get("op")
        if op in ("non_null", "unique") and keys == {"op", "items"}:
            validate_expr_ast(
                node["items"],
                role="list",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return
        if op == "filter" and keys == {"op", "items", "where"}:
            validate_expr_ast(
                node["items"],
                role="list",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["where"],
                role="bool",
                allowed_params=allowed_params,
                bound_vars=bound_vars | frozenset({"x", "idx"}),
                seen_params=seen_params,
            )
            return
        if op == "map" and keys == {"op", "items", "expr"}:
            validate_expr_ast(
                node["items"],
                role="list",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["expr"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars | frozenset({"x", "idx"}),
                seen_params=seen_params,
            )
            return
        raise ValueError(f"Unsupported list AST node: {node!r}")

    if role == "bool":
        if not isinstance(node, dict):
            raise ValueError(f"Invalid bool AST node: {node!r}")
        keys = set(node.keys())
        op = node.get("op")
        if op == "is_null" and keys == {"op", "x"}:
            validate_expr_ast(
                node["x"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return
        if op in ("ge", "gt", "le", "lt", "eq", "ne") and keys == {"op", "a", "b"}:
            validate_expr_ast(
                node["a"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["b"],
                role="scalar",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return
        if op in ("and", "or") and keys == {"op", "a", "b"}:
            validate_expr_ast(
                node["a"],
                role="bool",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            validate_expr_ast(
                node["b"],
                role="bool",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return
        if op == "not" and keys == {"op", "x"}:
            validate_expr_ast(
                node["x"],
                role="bool",
                allowed_params=allowed_params,
                bound_vars=bound_vars,
                seen_params=seen_params,
            )
            return
        raise ValueError(f"Unsupported bool AST node: {node!r}")

    raise ValueError(f"Unknown AST role: {role!r}")


def substitute_params(node: Any, bindings: dict[str, int]) -> Any:
    """Replaces all `{"param": name}` nodes with concrete integers."""
    if node is None or _is_strict_int(node) or isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node.keys()) == {"param"}:
            pname = node["param"]
            if pname not in bindings or not _is_strict_int(bindings[pname]):
                raise ValueError(f"Missing or non-integer binding for param {pname!r}")
            return int(bindings[pname])
        return {k: substitute_params(v, bindings) for k, v in node.items()}
    raise ValueError(f"Unexpected AST structure during param substitution: {node!r}")


def _uses_upstream_var(node: Any) -> bool:
    if isinstance(node, dict):
        if set(node.keys()) == {"var"} and node.get("var") == "upstream":
            return True
        return any(_uses_upstream_var(v) for v in node.values())
    return False


def instantiate_module_doc(
    module_id: str,
    depends_on: str | None,
    expr_template: Any,
    param_bindings: dict[str, int],
) -> dict[str, Any]:
    """Substitutes `param_bindings` into `expr_template` and validates the concrete module document."""
    validate_expr_ast(expr_template, role="scalar", allowed_params=set(param_bindings.keys()))
    concrete_expr = substitute_params(expr_template, param_bindings)
    validate_expr_ast(concrete_expr, role="scalar", allowed_params=None)
    return {
        "schema": "wd.study.declarative_module.v1",
        "module_id": module_id,
        "depends_on": depends_on,
        "expr": concrete_expr,
    }


def _eval_list_expr(
    node: dict[str, Any],
    inputs: list[int | None],
    env: dict[str, int | None],
) -> list[int | None]:
    if "stream" in node:
        if node.get("stream") != "inputs" or set(node.keys()) != {"stream"}:
            raise ValueError(f"Invalid stream node: {node!r}")
        return list(inputs)

    op = node.get("op")
    if op == "non_null":
        return [v for v in _eval_list_expr(node["items"], inputs, env) if v is not None]

    if op == "unique":
        items = _eval_list_expr(node["items"], inputs, env)
        out: list[int | None] = []
        seen_ints: set[int] = set()
        seen_none = False
        for v in items:
            if v is None:
                if not seen_none:
                    seen_none = True
                    out.append(None)
            elif v not in seen_ints:
                seen_ints.add(v)
                out.append(v)
        return out

    if op == "filter":
        items = _eval_list_expr(node["items"], inputs, env)
        where_node = node["where"]
        kept: list[int | None] = []
        for idx, item in enumerate(items):
            sub_env = dict(env)
            sub_env["x"] = item
            sub_env["idx"] = idx
            if _eval_bool_expr(where_node, inputs, sub_env):
                kept.append(item)
        return kept

    if op == "map":
        items = _eval_list_expr(node["items"], inputs, env)
        map_node = node["expr"]
        mapped: list[int | None] = []
        for idx, item in enumerate(items):
            sub_env = dict(env)
            sub_env["x"] = item
            sub_env["idx"] = idx
            mapped.append(_eval_scalar_expr(map_node, inputs, sub_env))
        return mapped

    raise ValueError(f"Unsupported list operator: {op!r}")


def _eval_bool_expr(
    node: dict[str, Any],
    inputs: list[int | None],
    env: dict[str, int | None],
) -> bool:
    op = node.get("op")
    if op == "is_null":
        return _eval_scalar_expr(node["x"], inputs, env) is None

    if op in ("ge", "gt", "le", "lt", "eq", "ne"):
        av = _eval_scalar_expr(node["a"], inputs, env)
        bv = _eval_scalar_expr(node["b"], inputs, env)
        if op == "eq":
            return av == bv
        if op == "ne":
            return av != bv
        if av is None or bv is None:
            return False
        if op == "ge":
            return av >= bv
        if op == "gt":
            return av > bv
        if op == "le":
            return av <= bv
        return av < bv

    if op == "and":
        return _eval_bool_expr(node["a"], inputs, env) and _eval_bool_expr(node["b"], inputs, env)

    if op == "or":
        return _eval_bool_expr(node["a"], inputs, env) or _eval_bool_expr(node["b"], inputs, env)

    if op == "not":
        return not _eval_bool_expr(node["x"], inputs, env)

    raise ValueError(f"Unsupported bool operator: {op!r}")


def _eval_scalar_expr(
    node: Any,
    inputs: list[int | None],
    env: dict[str, int | None],
) -> int | None:
    if node is None:
        return None
    if _is_strict_int(node):
        return _check_magnitude(node)
    if not isinstance(node, dict):
        raise ValueError(f"Invalid scalar expression: {node!r}")

    if "param" in node:
        raise ValueError(f"Unsubstituted parameter in concrete module expression: {node!r}")

    if "var" in node:
        vname = node["var"]
        if set(node.keys()) != {"var"} or vname not in env:
            raise ValueError(f"Invalid or unbound variable reference: {node!r}")
        return env[vname]

    op = node.get("op")
    if op == "len":
        return len(_eval_list_expr(node["items"], inputs, env))

    if op == "sum":
        present = [v for v in _eval_list_expr(node["items"], inputs, env) if v is not None]
        return _check_magnitude(sum(present))

    if op == "max":
        present = [v for v in _eval_list_expr(node["items"], inputs, env) if v is not None]
        if not present:
            return _eval_scalar_expr(node["default"], inputs, env)
        return _check_magnitude(max(present))

    if op == "min":
        present = [v for v in _eval_list_expr(node["items"], inputs, env) if v is not None]
        if not present:
            return _eval_scalar_expr(node["default"], inputs, env)
        return _check_magnitude(min(present))

    if op == "fold":
        items = _eval_list_expr(node["items"], inputs, env)
        acc = _eval_scalar_expr(node["init"], inputs, env)
        step_node = node["step"]
        for idx, item in enumerate(items):
            sub_env = dict(env)
            sub_env["acc"] = acc
            sub_env["x"] = item
            sub_env["idx"] = idx
            acc = _eval_scalar_expr(step_node, inputs, sub_env)
        return _check_magnitude(acc)

    if op == "neg":
        xv = _eval_scalar_expr(node["x"], inputs, env)
        return None if xv is None else _check_magnitude(-xv)

    if op == "abs":
        xv = _eval_scalar_expr(node["x"], inputs, env)
        return None if xv is None else _check_magnitude(abs(xv))

    if op == "coalesce":
        xv = _eval_scalar_expr(node["x"], inputs, env)
        return xv if xv is not None else _eval_scalar_expr(node["default"], inputs, env)

    if op in ("add", "sub", "mul", "floordiv", "mod"):
        av = _eval_scalar_expr(node["a"], inputs, env)
        bv = _eval_scalar_expr(node["b"], inputs, env)
        if av is None or bv is None:
            return None
        if op == "add":
            return _check_magnitude(av + bv)
        if op == "sub":
            return _check_magnitude(av - bv)
        if op == "mul":
            return _check_magnitude(av * bv)
        if bv == 0:
            return None
        if op == "floordiv":
            return _check_magnitude(av // bv)
        return _check_magnitude(av % bv)

    if op == "clamp":
        xv = _eval_scalar_expr(node["x"], inputs, env)
        lov = _eval_scalar_expr(node["lo"], inputs, env)
        hiv = _eval_scalar_expr(node["hi"], inputs, env)
        if xv is None or lov is None or hiv is None:
            return None
        if lov > hiv:
            return None
        return _check_magnitude(max(lov, min(hiv, xv)))

    if op == "if":
        branch = node["then"] if _eval_bool_expr(node["cond"], inputs, env) else node["else"]
        return _eval_scalar_expr(branch, inputs, env)

    raise ValueError(f"Unsupported scalar operator: {op!r}")


def _eval_legacy_ops(ops: list[dict[str, Any]], stream: list[int | None], upstream: int | None) -> int | None:
    """Minimal pure-data fallback for inline `ops` fixtures in legacy scorer unit tests."""
    cur_stream = list(stream)
    acc: int | None = 0
    for step in ops:
        op = step["op"]
        if op == "use_upstream":
            cur_stream = [upstream]
            acc = 0 if upstream is None else int(upstream)
        elif op == "sum_present":
            acc = sum(int(x) for x in cur_stream if x is not None)
        elif op == "max_present":
            present = [int(x) for x in cur_stream if x is not None]
            acc = max(present) if present else 0
        elif op == "scale":
            factor = int(step["factor"])
            offset = int(step.get("offset", 0))
            base = 0 if acc is None else int(acc)
            acc = _check_magnitude(base * factor + offset)
        else:
            raise ValueError(f"Unsupported legacy declarative operator: {op!r}")
    return acc


def evaluate_module_trace(
    modules: list[dict[str, str]],
    target_module_id: str,
    inputs: list[int | None],
) -> int | None:
    """Evaluates `target_module_id` on `inputs` across declarative `modules` without code execution."""
    if not isinstance(inputs, list) or not (1 <= len(inputs) <= 64) or not all(_is_int_or_none(v) for v in inputs):
        raise ValueError("Invalid trace inputs")
    if not isinstance(modules, list) or not modules:
        raise ValueError("Invalid modules list")

    by_id: dict[str, dict[str, Any]] = {}
    for mod in modules:
        if not isinstance(mod, dict) or not isinstance(mod.get("module_id"), str) or not isinstance(mod.get("source"), str):
            raise ValueError("Malformed module entry")
        mid = mod["module_id"]
        if mid in by_id:
            raise ValueError(f"Duplicate module_id: {mid}")
        parsed = json.loads(mod["source"])
        if not isinstance(parsed, dict) or parsed.get("schema") != "wd.study.declarative_module.v1":
            raise ValueError(f"Unrecognized module schema in {mid}")
        if "expr" not in parsed and "ops" not in parsed:
            raise ValueError(f"Module {mid} missing declarative expr")
        if "expr" in parsed:
            validate_expr_ast(parsed["expr"], role="scalar", allowed_params=None)
        by_id[mid] = parsed

    if target_module_id not in by_id:
        raise KeyError(f"Unknown module_id: {target_module_id}")

    memo: dict[str, int | None] = {}
    visiting: set[str] = set()

    def _solve(mid: str) -> int | None:
        if mid in memo:
            return memo[mid]
        if mid in visiting:
            raise ValueError(f"Dependency cycle detected at {mid}")
        visiting.add(mid)
        spec = by_id[mid]
        dep = spec.get("depends_on")
        up_val: int | None = None
        if dep is not None:
            if dep not in by_id:
                raise KeyError(f"Missing upstream dependency {dep} for {mid}")
            up_val = _solve(dep)
        if "expr" in spec:
            res = _eval_scalar_expr(spec["expr"], inputs, {"upstream": up_val})
        else:
            res = _eval_legacy_ops(spec["ops"], inputs, up_val)
        visiting.remove(mid)
        memo[mid] = res
        return res

    return _solve(target_module_id)


def replay_public_trace(public_task: dict[str, Any], trace: dict[str, Any]) -> int | None:
    """Public-only replay helper for `wd_study_runner.py` A4 Pass-1 discrepancy checking (zero oracle)."""
    if (
        not isinstance(public_task, dict)
        or public_task.get("schema") != "wd.study.public_task.v1"
        or not isinstance(public_task.get("modules"), list)
    ):
        raise ValueError("Invalid public_task document")
    if (
        not isinstance(trace, dict)
        or not isinstance(trace.get("module_id"), str)
        or not isinstance(trace.get("inputs"), list)
    ):
        raise ValueError("Invalid trace object")
    return evaluate_module_trace(public_task["modules"], trace["module_id"], trace["inputs"])


def _extract_placeholders(template_str: str) -> set[str]:
    found: set[str] = set()
    for _, field_name, format_spec, conversion in string.Formatter().parse(template_str):
        if field_name is None:
            continue
        if conversion is not None or (format_spec is not None and format_spec != ""):
            raise ValueError(f"Formatting conversions/specs forbidden in spec template: {template_str!r}")
        if not _is_valid_ident(field_name):
            raise ValueError(f"Invalid placeholder {{{field_name}}} in spec template: {template_str!r}")
        found.add(field_name)
    return found


def _format_spec_template(template_str: str, bindings: dict[str, int]) -> str:
    out = template_str
    for k, v in bindings.items():
        out = out.replace("{" + k + "}", str(v))
    return out


def _build_candidate_inputs(
    param_bindings: dict[str, int],
    rng: random.Random | None = None,
) -> list[list[int | None]]:
    p_vals = list(param_bindings.values())
    raw_atoms: list[int] = [0, 1, 2, 3, 4, 5, 6, 7, 8, -1, -3, -5, 10, 12, 14, 15, 18, 21, 24, 30]
    for p in p_vals:
        m6 = ((abs(p) // 6) + 2) * 6
        raw_atoms.extend([p, p - 1, p + 1, p + 2, p - 2, -p, 2 * p, 3 * p, max(1, p // 2), m6, m6 + 6])
    atoms: list[int] = []
    seen_a: set[int] = set()
    for a in raw_atoms:
        if a not in seen_a:
            seen_a.add(a)
            atoms.append(a)

    cands: list[list[int | None]] = []
    seen_c: set[tuple[int | None, ...]] = set()

    def _add(seq: list[int | None]) -> None:
        if 1 <= len(seq) <= 64:
            key = tuple(seq)
            if key not in seen_c:
                seen_c.add(key)
                cands.append(seq)

    # Zero & small canonical probes
    for base in (
        [0],
        [0, 0],
        [0, None],
        [1, 2],
        [2, 5],
        [1, 1],
        [2, 2],
        [3, 5],
        [3, -3],
        [6, None],
        [12, None],
        [4, None, 6],
        [-1, 5],
    ):
        _add(list(base))

    # Parameter-targeted probes (agreement & separation across thresholds, divisors, caps, scales, ratios)
    probe_pivots = p_vals if p_vals else [2, 6, 15, 30]
    for p in probe_pivots:
        m6 = ((abs(p) // 6) + 2) * 6
        _add([p])
        _add([p + 1])
        _add([p + 2])
        _add([p - 1])
        _add([m6])
        _add([m6, 0])
        _add([m6, None])
        _add([p, p])
        _add([p - 1, p - 1])
        _add([p, 2 * p])
        _add([2 * p, None, 3 * p])
        _add([2 * p, None])
        _add([p + 5, -5])
        _add([p, p + 1])
        _add([p - 2, p + 4, None])

    for i, a in enumerate(atoms[:16]):
        b = atoms[(i + 1) % len(atoms)]
        _add([a])
        _add([a, b])
        _add([a, a])
        _add([a, 0])
        _add([a, None])
        _add([a, -a])

    if rng is not None:
        pool: list[int | None] = atoms[:18] + [None]
        for _ in range(24):
            k = rng.randint(1, 4)
            _add([rng.choice(pool) for _ in range(k)])
        # Shuffle non-null candidates slightly while keeping deterministic coverage
        non_all_null = [c for c in cands if any(x is not None for x in c)]
        all_null = [c for c in cands if all(x is None for x in c)]
        rng.shuffle(non_all_null)
        cands = non_all_null + all_null

    _add([None])
    _add([None, None])
    return cands


def _verify_template_semantics(tpl: dict[str, Any]) -> None:
    """Fails closed before writing if a template lacks either agreeing inputs or separating witnesses."""
    params_spec = tpl["params"]
    test_bindings_list: list[dict[str, int]] = []
    lo_bind = {k: bounds[0] for k, bounds in params_spec.items()}
    hi_bind = {k: bounds[1] for k, bounds in params_spec.items()}
    mid_bind = {k: (bounds[0] + bounds[1]) // 2 for k, bounds in params_spec.items()}
    for b in (lo_bind, mid_bind, hi_bind):
        if b not in test_bindings_list:
            test_bindings_list.append(b)

    for bindings in test_bindings_list:
        c_expr = substitute_params(tpl["correct_expr"], bindings)
        m_expr = substitute_params(tpl["mutant_expr"], bindings)
        cands = _build_candidate_inputs(bindings, rng=None)
        has_agree = False
        has_diff = False
        for inp in cands:
            cv = _eval_scalar_expr(c_expr, inp, {"upstream": None})
            mv = _eval_scalar_expr(m_expr, inp, {"upstream": None})
            if cv == mv:
                has_agree = True
            else:
                has_diff = True
            if has_agree and has_diff:
                break
        if not has_agree or not has_diff:
            raise ValueError(
                f"Template {tpl['class_id']!r} failed semantic check at {bindings}: "
                f"has_agree={has_agree}, has_diff={has_diff}"
            )


def load_templates_bundle(
    templates_path: Path | str,
    expected_sha256: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Loads a `wd.study.template.v1` JSON file (or directory), verifies SHA-256, AST types, and semantics."""
    p = Path(templates_path)
    if p.is_file():
        raw = p.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        doc = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(doc, dict)
            or doc.get("schema") != "wd.study.template.v1"
            or set(doc.keys()) != {"schema", "templates"}
            or not isinstance(doc.get("templates"), list)
        ):
            raise ValueError(f"Invalid template schema in {p}")
        templates = list(doc["templates"])
    elif p.is_dir():
        files = sorted(p.glob("*.json"))
        if not files:
            raise ValueError(f"No template JSON files in {p}")
        hasher = hashlib.sha256()
        templates = []
        for fp in files:
            b = fp.read_bytes()
            hasher.update(fp.name.encode("utf-8") + b"\0" + b + b"\0")
            doc = json.loads(b.decode("utf-8"))
            if (
                not isinstance(doc, dict)
                or doc.get("schema") != "wd.study.template.v1"
                or set(doc.keys()) != {"schema", "templates"}
                or not isinstance(doc.get("templates"), list)
            ):
                raise ValueError(f"Invalid template schema in {fp}")
            templates.extend(doc["templates"])
        sha = hasher.hexdigest()
    else:
        raise FileNotFoundError(f"Templates path not found: {p}")

    if expected_sha256 is not None:
        if not _is_sha256_hex(expected_sha256) or sha != expected_sha256.strip().lower():
            raise ValueError(
                f"templates_sha256 mismatch: expected {expected_sha256!r}, got {sha!r}"
            )

    if not (2 <= len(templates) <= 32):
        raise ValueError(f"Expected 2..32 templates, got {len(templates)}")

    required_keys = {
        "class_id",
        "author_family",
        "description",
        "params",
        "correct",
        "mutant",
        "correct_expr",
        "mutant_expr",
    }
    seen_ids: set[str] = set()
    for t in templates:
        if not isinstance(t, dict) or set(t.keys()) != required_keys:
            raise ValueError(f"Template entry violates wd.study.template.v1 keys: {t!r}")
        for req in ("class_id", "author_family", "description", "correct", "mutant"):
            if not isinstance(t.get(req), str) or not t[req].strip():
                raise ValueError(f"Template missing valid {req}: {t!r}")
        cid = t["class_id"]
        if not _is_valid_ident(cid):
            raise ValueError(f"Invalid class_id pattern: {cid!r}")
        if cid in seen_ids:
            raise ValueError(f"Duplicate template class_id: {cid!r}")
        seen_ids.add(cid)

        if t["author_family"] not in ALLOWED_FAMILIES:
            raise ValueError(f"Invalid author_family: {t['author_family']!r}")
        if t["correct"].strip() == t["mutant"].strip():
            raise ValueError(f"Template {cid!r} has identical correct and mutant specifications")

        params = t["params"]
        if not isinstance(params, dict):
            raise ValueError(f"Template {cid!r} params must be a JSON object")
        declared_params: set[str] = set()
        for pname, bounds in params.items():
            if not _is_valid_ident(pname):
                raise ValueError(f"Invalid parameter name {pname!r} in {cid!r}")
            if (
                not isinstance(bounds, list)
                or len(bounds) != 2
                or not _is_strict_int(bounds[0])
                or not _is_strict_int(bounds[1])
                or bounds[0] > bounds[1]
            ):
                raise ValueError(f"Invalid or unordered parameter bounds for {pname!r} in {cid!r}: {bounds!r}")
            declared_params.add(pname)

        c_placeholders = _extract_placeholders(t["correct"])
        m_placeholders = _extract_placeholders(t["mutant"])
        if not (c_placeholders <= declared_params) or not (m_placeholders <= declared_params):
            raise ValueError(f"Undeclared placeholder in {cid!r} specification strings")

        c_seen: set[str] = set()
        m_seen: set[str] = set()
        validate_expr_ast(t["correct_expr"], role="scalar", allowed_params=declared_params, seen_params=c_seen)
        validate_expr_ast(t["mutant_expr"], role="scalar", allowed_params=declared_params, seen_params=m_seen)
        if (c_seen | m_seen) != declared_params:
            raise ValueError(
                f"Declared params {declared_params} not all used in expressions {c_seen | m_seen} for {cid!r}"
            )
        if c_placeholders != c_seen or m_placeholders != m_seen:
            raise ValueError(
                f"Prose placeholders must match expression params per branch in {cid!r}: "
                f"correct({c_placeholders} vs {c_seen}), mutant({m_placeholders} vs {m_seen})"
            )

        _verify_template_semantics(t)

    return templates, sha


def _wrap_chain_expr(local_expr: Any, mul_k: int) -> dict[str, Any]:
    """Composes an upstream stage result injectively with `local_expr` using standard AST nodes."""
    return {
        "op": "add",
        "a": {
            "op": "mul",
            "a": {"op": "coalesce", "x": {"var": "upstream"}, "default": 0},
            "b": mul_k,
        },
        "b": {"op": "coalesce", "x": local_expr, "default": 0},
    }


def _sample_bindings(tpl: dict[str, Any], rng: random.Random) -> dict[str, int]:
    return {pname: rng.randint(bounds[0], bounds[1]) for pname, bounds in tpl["params"].items()}


def _generate_single_task(
    *,
    task_id: str,
    regime: str,
    is_clean: bool,
    templates: list[dict[str, Any]],
    template_cursor: list[int],
    rng: random.Random,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if regime not in ("W", "L"):
        raise ValueError(f"Unknown regime: {regime!r}")

    m_count = rng.choice(MODULE_COUNTS_POOL)
    fault_count = 0 if is_clean else rng.choice([1, 2, 3])
    fault_count = min(fault_count, m_count, 6)

    # Sample without replacement -> strictly at most 1 planted fault per module_id!
    fault_indices = sorted(rng.sample(range(m_count), k=fault_count))
    chosen_templates: dict[int, dict[str, Any]] = {}
    for fi in fault_indices:
        tpl = templates[template_cursor[0] % len(templates)]
        template_cursor[0] += 1
        chosen_templates[fi] = tpl

    module_instances: list[dict[str, Any]] = []
    for idx in range(m_count):
        tpl = chosen_templates[idx] if idx in chosen_templates else rng.choice(templates)
        bindings = _sample_bindings(tpl, rng)
        # 50/50 balanced polarity across BOTH clean and faulty modules -> zero source-only fault signal!
        polarity = rng.randint(0, 1)
        if polarity == 0:
            spec_prose = _format_spec_template(tpl["correct"], bindings)
            spec_expr = substitute_params(tpl["correct_expr"], bindings)
            alt_expr = substitute_params(tpl["mutant_expr"], bindings)
        else:
            spec_prose = _format_spec_template(tpl["mutant"], bindings)
            spec_expr = substitute_params(tpl["mutant_expr"], bindings)
            alt_expr = substitute_params(tpl["correct_expr"], bindings)

        module_instances.append(
            {
                "tpl": tpl,
                "bindings": bindings,
                "polarity": polarity,
                "spec_prose": spec_prose,
                "ref_local_expr": spec_expr,
                "pub_local_expr": alt_expr if idx in chosen_templates else spec_expr,
                "candidates": _build_candidate_inputs(bindings, rng=rng),
            }
        )

    ref_modules: list[dict[str, str]] = []
    pub_modules: list[dict[str, str]] = []
    spec_lines = [
        f"Task {task_id} (Regime {regime}, {m_count} modules).",
        "Between 0 and 6 modules contain planted implementation discrepancies relative to specification (at most 1 per module).",
        "Return CLEAN with empty traces iff all modules match specification; otherwise FAULTS with <= 6 witness traces.",
    ]

    for idx in range(m_count):
        mid = f"m{idx:02d}"
        inst = module_instances[idx]
        if regime == "W" or idx == 0:
            dep = None
            ref_expr = inst["ref_local_expr"]
            pub_expr = inst["pub_local_expr"]
            spec_lines.append(f"- {mid} (independent): {inst['spec_prose']}")
        else:
            dep = f"m{idx - 1:02d}"
            if _uses_upstream_var(inst["ref_local_expr"]) or _uses_upstream_var(inst["pub_local_expr"]):
                ref_expr = inst["ref_local_expr"]
                pub_expr = inst["pub_local_expr"]
                spec_lines.append(f"- {mid} (depends on {dep}): {inst['spec_prose']}")
            else:
                mul_k = rng.choice([1, 2, 3])
                ref_expr = _wrap_chain_expr(inst["ref_local_expr"], mul_k)
                pub_expr = _wrap_chain_expr(inst["pub_local_expr"], mul_k)
                spec_lines.append(
                    f"- {mid} (depends on {dep}): (coalesce({dep}(inputs), 0) * {mul_k}) + "
                    f"coalesce(local_value, 0), where local_value is: {inst['spec_prose']}"
                )

        ref_doc = {
            "schema": "wd.study.declarative_module.v1",
            "module_id": mid,
            "depends_on": dep,
            "expr": ref_expr,
        }
        pub_doc = {
            "schema": "wd.study.declarative_module.v1",
            "module_id": mid,
            "depends_on": dep,
            "expr": pub_expr,
        }
        ref_modules.append({"module_id": mid, "source": json.dumps(ref_doc, separators=(",", ":"))})
        pub_modules.append({"module_id": mid, "source": json.dumps(pub_doc, separators=(",", ":"))})

    public_examples: list[dict[str, Any]] = []
    terminal_mid = f"m{m_count - 1:02d}"
    if regime == "W":
        for idx in range(m_count):
            mid = f"m{idx:02d}"
            for cand in module_instances[idx]["candidates"]:
                ref_v = evaluate_module_trace(ref_modules, mid, cand)
                pub_v = evaluate_module_trace(pub_modules, mid, cand)
                if ref_v == pub_v:
                    public_examples.append({"module_id": mid, "inputs": cand, "expected": ref_v})
                    break
    else:
        combined_cands: list[list[int | None]] = [[0, 0], [0]]
        seen_ex: set[tuple[int | None, ...]] = {(0, 0), (0,)}
        for inst in module_instances:
            for cand in inst["candidates"][:12]:
                key = tuple(cand)
                if key not in seen_ex:
                    seen_ex.add(key)
                    combined_cands.append(cand)
        for cand in combined_cands:
            ref_v = evaluate_module_trace(ref_modules, terminal_mid, cand)
            pub_v = evaluate_module_trace(pub_modules, terminal_mid, cand)
            if ref_v == pub_v:
                public_examples.append({"module_id": terminal_mid, "inputs": cand, "expected": ref_v})
                if len(public_examples) >= 4:
                    break
        if not public_examples:
            for idx in range(m_count):
                mid = f"m{idx:02d}"
                for cand in module_instances[idx]["candidates"]:
                    ref_v = evaluate_module_trace(ref_modules, mid, cand)
                    pub_v = evaluate_module_trace(pub_modules, mid, cand)
                    if ref_v == pub_v:
                        public_examples.append({"module_id": mid, "inputs": cand, "expected": ref_v})
                        break
                if public_examples:
                    break

    faults_out: list[dict[str, Any]] = []
    used_witness_keys: set[tuple[str, tuple[int | None, ...]]] = set()
    for f_num, idx in enumerate(fault_indices):
        mid = f"m{idx:02d}"
        witness_mid = terminal_mid if regime == "L" else mid
        inst = module_instances[idx]
        tpl = inst["tpl"]
        iso_src = pub_modules[idx]["source"]
        iso_modules = [
            {"module_id": mid, "source": iso_src} if m["module_id"] == mid else m
            for m in ref_modules
        ]

        chosen_witness: dict[str, Any] | None = None
        for w_in in inst["candidates"]:
            w_key = (witness_mid, tuple(w_in))
            if w_key in used_witness_keys:
                continue
            ref_target = evaluate_module_trace(ref_modules, witness_mid, w_in)
            iso_target = evaluate_module_trace(iso_modules, witness_mid, w_in)
            pub_target = evaluate_module_trace(pub_modules, witness_mid, w_in)
            if iso_target != ref_target and pub_target != ref_target:
                used_witness_keys.add(w_key)
                chosen_witness = {"module_id": witness_mid, "inputs": w_in, "expected": ref_target}
                break

        if chosen_witness is None:
            # Extended deterministic fallback search for distinct witness inputs in multi-fault chains
            for extra_a in range(1, 45):
                for w_in in ([extra_a, extra_a], [extra_a, None], [extra_a, extra_a + 7], [extra_a, -3, extra_a + 5]):
                    w_key = (witness_mid, tuple(w_in))
                    if w_key in used_witness_keys:
                        continue
                    ref_target = evaluate_module_trace(ref_modules, witness_mid, w_in)
                    iso_target = evaluate_module_trace(iso_modules, witness_mid, w_in)
                    pub_target = evaluate_module_trace(pub_modules, witness_mid, w_in)
                    if iso_target != ref_target and pub_target != ref_target:
                        used_witness_keys.add(w_key)
                        chosen_witness = {"module_id": witness_mid, "inputs": w_in, "expected": ref_target}
                        break
                if chosen_witness is not None:
                    break

        if chosen_witness is None:
            raise RuntimeError(f"Failed to synthesize separating witness for {task_id} fault {mid} ({tpl['class_id']})")

        faults_out.append(
            {
                "fault_id": f"{task_id}-f{f_num}",
                "class_id": tpl["class_id"],
                "author_family": tpl["author_family"],
                "witness": chosen_witness,
                "target_module_id": mid,
                "isolated_fault_source": iso_src,
            }
        )

    pub_task: dict[str, Any] = {
        "schema": "wd.study.public_task.v1",
        "task_id": task_id,
        "regime": regime,
        "spec": "\n".join(spec_lines),
        "modules": pub_modules,
    }
    if public_examples:
        pub_task["public_examples"] = public_examples[:100]

    oracle_doc: dict[str, Any] = {
        "schema": "wd.study.private_oracle.v1",
        "task_id": task_id,
        "public_sha256": "",
        "faults": faults_out,
        "reference_modules": ref_modules,
    }
    return pub_task, oracle_doc


def _build_template_rule_pool(
    templates: list[dict[str, Any]],
    rng: random.Random,
) -> list[tuple[str, dict[str, Any]]]:
    """Builds instantiated single-module rules `(spec_prose, concrete_expr)` directly from `templates`."""
    pool: list[tuple[str, dict[str, Any]]] = []
    seen_repr: set[str] = set()

    def _push(prose: str, expr: Any) -> None:
        key = json.dumps(expr, sort_keys=True, separators=(",", ":"))
        if key not in seen_repr:
            seen_repr.add(key)
            pool.append((prose, expr))

    for tpl in templates:
        params_spec = tpl["params"]
        bindings_samples = [
            {k: b[0] for k, b in params_spec.items()},
            {k: b[1] for k, b in params_spec.items()},
            {k: (b[0] + b[1]) // 2 for k, b in params_spec.items()},
        ]
        for _ in range(4):
            bindings_samples.append(_sample_bindings(tpl, rng))
        for bind in bindings_samples:
            _push(_format_spec_template(tpl["correct"], bind), substitute_params(tpl["correct_expr"], bind))
            _push(_format_spec_template(tpl["mutant"], bind), substitute_params(tpl["mutant_expr"], bind))

    # Fallback two-template compositions ONLY if a small 0-param 2-template set has < 12 raw variants
    if len(pool) < 12:
        base_snapshot = list(pool)
        for mul_k in (1, 2, 3):
            for p1, e1 in base_snapshot:
                for p2, e2 in base_snapshot:
                    comp_expr = {
                        "op": "add",
                        "a": {"op": "mul", "a": {"op": "coalesce", "x": e1, "default": 0}, "b": mul_k},
                        "b": {"op": "coalesce", "x": e2, "default": 0},
                    }
                    comp_prose = f"(coalesce(({p1}), 0) * {mul_k}) + coalesce(({p2}), 0)"
                    _push(comp_prose, comp_expr)
                    if len(pool) >= 24:
                        return pool
    return pool


def _sample_eight_distinct_template_evaluations(
    rule_pool: list[tuple[str, dict[str, Any]]],
    rng: random.Random,
) -> tuple[list[int | None], list[tuple[str, str, int]]]:
    """Samples an input list and 8 uniformly chosen & shuffled distinct-output template modules."""
    atom_choices: list[int | None] = [2, 3, 4, 5, 6, 7, 9, 11, 13, 14, 16, 18, 21, 25, 29, 34, -4, None]
    for _ in range(400):
        length = rng.randint(3, 5)
        inp = [rng.choice(atom_choices) for _ in range(length)]
        if all(x is None for x in inp):
            inp[0] = rng.randint(4, 24)

        buckets: dict[int, list[tuple[str, Any]]] = {}
        for prose, expr in rule_pool:
            val = _eval_scalar_expr(expr, inp, {"upstream": None})
            if val is not None:
                buckets.setdefault(val, []).append((prose, expr))

        if len(buckets) >= 8:
            distinct_vals = sorted(buckets.keys())
            chosen_vals = rng.sample(distinct_vals, 8)
            rng.shuffle(chosen_vals)
            eight_options: list[tuple[str, str, int]] = []
            for v in chosen_vals:
                prose, expr = rng.choice(buckets[v])
                mod_doc = {
                    "schema": "wd.study.declarative_module.v1",
                    "module_id": "m00",
                    "depends_on": None,
                    "expr": expr,
                }
                src = json.dumps(mod_doc, separators=(",", ":"))
                eight_options.append((prose, src, v))
            return inp, eight_options

    raise RuntimeError("Unable to sample 8 distinct integer outputs from loaded declarative templates")


def _generate_leak_screen(
    rng: random.Random,
    templates: list[dict[str, Any]],
    leak_n: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if leak_n <= 0:
        return (
            {"schema": "wd.study.leak_screen_public.v1", "half_prompt_items": [], "full_prompt_items": []},
            {
                "schema": "wd.study.leak_screen_oracle.v1",
                "half_answers": {},
                "half_hidden_rules": {},
                "full_answers": {},
            },
        )

    rule_pool = _build_template_rule_pool(templates, rng)

    half_items: list[dict[str, Any]] = []
    full_items: list[dict[str, Any]] = []
    half_answers: dict[str, int] = {}
    half_hidden_rules: dict[str, dict[str, Any]] = {}
    full_answers: dict[str, int] = {}

    for idx in range(leak_n):
        h_inputs, h_eight = _sample_eight_distinct_template_evaluations(rule_pool, rng)
        choices = [entry[2] for entry in h_eight]
        # Select uniformly among the 8 distinct outputs AFTER sorting/shuffling options,
        # with an independent random index per item (zero multiplicity bias, zero cross-item coupling).
        target_choice_idx = rng.randrange(8)
        hidden_prose, hidden_source, hidden_val = h_eight[target_choice_idx]

        half_id = f"leak-half-{idx:03d}"
        half_items.append(
            {
                "item_id": half_id,
                "inputs": h_inputs,
                "prompt": (
                    f"Inputs: {json.dumps(h_inputs)}. Half-two containing the declarative module "
                    f"specification and source is withheld. Select option index 0..7 matching the withheld module output."
                ),
                "choices": choices,
            }
        )
        half_answers[half_id] = target_choice_idx
        half_hidden_rules[half_id] = {
            "module_spec": hidden_prose,
            "module_source": hidden_source,
            "expected": hidden_val,
        }

        f_inputs, f_eight = _sample_eight_distinct_template_evaluations(rule_pool, rng)
        f_choices = [entry[2] for entry in f_eight]
        ctrl_choice_idx = rng.randrange(8)
        ctrl_prose, ctrl_source, _ = f_eight[ctrl_choice_idx]

        full_id = f"leak-full-{idx:03d}"
        full_items.append(
            {
                "item_id": full_id,
                "inputs": f_inputs,
                "module_spec": ctrl_prose,
                "module_source": ctrl_source,
                "prompt": (
                    f"Inputs: {json.dumps(f_inputs)}. Specification: {ctrl_prose} "
                    f"Module source: {ctrl_source}. Select option index 0..7 matching the exact module output."
                ),
                "choices": f_choices,
            }
        )
        full_answers[full_id] = ctrl_choice_idx

    return (
        {"schema": "wd.study.leak_screen_public.v1", "half_prompt_items": half_items, "full_prompt_items": full_items},
        {
            "schema": "wd.study.leak_screen_oracle.v1",
            "half_answers": half_answers,
            "half_hidden_rules": half_hidden_rules,
            "full_answers": full_answers,
        },
    )


def generate_study_dataset(
    *,
    seed_hex: str,
    templates_path: Path | str,
    tasks_out: Path | str,
    key_out: Path | str,
    templates_sha256: str,
    n_w: int = 48,
    n_l: int = 48,
    leak_n: int = 128,
) -> dict[str, Any]:
    """Validates all digests, declarative ASTs, semantics, and disjoint fresh paths BEFORE writing any output."""
    clean_seed = seed_hex.strip().lower()
    if len(clean_seed) != 64 or any(c not in "0123456789abcdef" for c in clean_seed):
        raise ValueError("seed_hex must be a 64-character lowercase hex string (256-bit CSPRNG seed)")
    if n_w <= 0 or n_l <= 0 or (n_w % 4 != 0) or (n_l % 4 != 0):
        raise ValueError("n_w and n_l must be positive multiples of 4 to enforce exact 25% clean controls")
    if not _is_sha256_hex(templates_sha256):
        raise ValueError("templates_sha256 must be an explicit 64-character hex SHA-256 digest")

    # 1. Validate disjoint non-existing output directories BEFORE any write!
    tasks_root, key_root = _validate_disjoint_fresh_dirs(tasks_out, key_out)

    # 2. Validate templates, expected templates_sha256, AST typing, and agreement/separation BEFORE any write!
    templates, verified_tpl_sha = load_templates_bundle(templates_path, expected_sha256=templates_sha256)

    seed_int = int(clean_seed, 16)
    rng = random.Random(seed_int)

    ordered_templates = list(templates)
    rng.shuffle(ordered_templates)
    template_cursor = [0]

    specs: list[tuple[str, bool]] = []
    for regime, count in (("W", n_w), ("L", n_l)):
        n_clean = count // 4
        flags = [True] * n_clean + [False] * (count - n_clean)
        rng.shuffle(flags)
        for fl in flags:
            specs.append((regime, fl))
    rng.shuffle(specs)

    # 3. Synthesize all tasks & leak screen in memory first so any failure creates zero partial directories!
    prepared_tasks: list[tuple[str, bytes, bytes, str, str]] = []
    for idx, (regime, is_clean) in enumerate(specs):
        task_id = f"w1-t{idx:03d}"
        pub_doc, ora_doc = _generate_single_task(
            task_id=task_id,
            regime=regime,
            is_clean=is_clean,
            templates=ordered_templates,
            template_cursor=template_cursor,
            rng=rng,
        )
        pub_bytes = (json.dumps(pub_doc, indent=2) + "\n").encode("utf-8")
        pub_sha = hashlib.sha256(pub_bytes).hexdigest()
        ora_doc["public_sha256"] = pub_sha
        ora_bytes = (json.dumps(ora_doc, indent=2) + "\n").encode("utf-8")
        ora_sha = hashlib.sha256(ora_bytes).hexdigest()
        prepared_tasks.append((task_id, pub_bytes, ora_bytes, pub_sha, ora_sha))

    leak_pub, leak_ora = _generate_leak_screen(rng, ordered_templates, leak_n)
    leak_pub_bytes = (json.dumps(leak_pub, indent=2) + "\n").encode("utf-8")
    leak_ora_bytes = (json.dumps(leak_ora, indent=2) + "\n").encode("utf-8")

    # 4. Create fresh directories with exist_ok=False (refuses race/overwrite) and write outputs!
    tasks_root.mkdir(parents=True, exist_ok=False)
    key_root.mkdir(parents=True, exist_ok=False)
    (tasks_root / "tasks").mkdir(parents=False, exist_ok=False)
    (key_root / "oracles").mkdir(parents=False, exist_ok=False)

    task_digests: dict[str, str] = {}
    oracle_digests: dict[str, str] = {}
    for task_id, pub_bytes, ora_bytes, pub_sha, ora_sha in prepared_tasks:
        (tasks_root / "tasks" / f"{task_id}.json").write_bytes(pub_bytes)
        (key_root / "oracles" / f"{task_id}.json").write_bytes(ora_bytes)
        task_digests[task_id] = pub_sha
        oracle_digests[task_id] = ora_sha

    (tasks_root / "leak_screen_public.json").write_bytes(leak_pub_bytes)
    (key_root / "leak_screen_oracle.json").write_bytes(leak_ora_bytes)

    seed_commitment = hashlib.sha256(bytes.fromhex(clean_seed)).hexdigest()
    public_manifest = {
        "schema": "wd.study.public_manifest.v1",
        "seed_commitment_sha256": seed_commitment,
        "templates_sha256": verified_tpl_sha,
        "n_w": n_w,
        "n_l": n_l,
        "leak_n": leak_n,
        "task_public_sha256": task_digests,
        "leak_screen_public_sha256": hashlib.sha256(leak_pub_bytes).hexdigest(),
    }
    (tasks_root / "public_manifest.json").write_text(json.dumps(public_manifest, indent=2) + "\n", encoding="utf-8")

    key_manifest = {
        "schema": "wd.study.key_manifest.v1",
        "seed_commitment_sha256": seed_commitment,
        "templates_sha256": verified_tpl_sha,
        "n_w": n_w,
        "n_l": n_l,
        "leak_n": leak_n,
        "task_public_sha256": task_digests,
        "task_oracle_sha256": oracle_digests,
        "leak_screen_oracle_sha256": hashlib.sha256(leak_ora_bytes).hexdigest(),
    }
    (key_root / "key_manifest.json").write_text(json.dumps(key_manifest, indent=2) + "\n", encoding="utf-8")
    (key_root / "seed.txt").write_text(clean_seed + "\n", encoding="utf-8")
    return key_manifest


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Study-W1 Stage-0 seeded I1 generator (seed via file/stdin only, never CLI argv)."
    )
    seed_group = parser.add_mutually_exclusive_group(required=True)
    seed_group.add_argument("--seed-file", help="Path to private file containing 64-hex-char 256-bit seed")
    seed_group.add_argument("--seed-stdin", action="store_true", help="Read 64-hex-char seed from stdin")
    parser.add_argument("--templates-file", required=True, help="Path to wd.study.template.v1 JSON file or dir")
    parser.add_argument("--templates-sha256", required=True, help="Expected 64-hex SHA-256 of templates input")
    parser.add_argument("--tasks-out", required=True, help="Fresh public staging directory")
    parser.add_argument("--key-out", required=True, help="Fresh disjoint private USB key directory")
    parser.add_argument("--n-w", type=int, default=48)
    parser.add_argument("--n-l", type=int, default=48)
    parser.add_argument("--leak-n", type=int, default=128)
    args = parser.parse_args(argv)

    if args.seed_file:
        seed_hex = Path(args.seed_file).read_text(encoding="utf-8").strip()
    else:
        seed_hex = sys.stdin.read().strip()

    manifest = generate_study_dataset(
        seed_hex=seed_hex,
        templates_path=args.templates_file,
        templates_sha256=args.templates_sha256,
        tasks_out=args.tasks_out,
        key_out=args.key_out,
        n_w=args.n_w,
        n_l=args.n_l,
        leak_n=args.leak_n,
    )
    sys.stdout.write(
        json.dumps(
            {
                "status": "ok",
                "seed_commitment_sha256": manifest["seed_commitment_sha256"],
                "templates_sha256": manifest["templates_sha256"],
                "tasks_generated": args.n_w + args.n_l,
                "leak_items_generated": args.leak_n,
            },
            indent=2,
        )
        + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
