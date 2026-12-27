"""Study-W1 Stage-0 seeded I1 task & leak-screen generator (`wd_study_gen_i1.py`).

Pure Python 3 standard library only (zero repository imports, zero dynamic code execution).
Security & plan-fidelity invariants:
- Rejects equal, ancestor, or descendant `tasks_out` / `key_out` paths in both directions and
  refuses pre-existing output directories (fresh directories only, no overwrite) BEFORE writing.
- CLI accepts secret seed ONLY via `--seed-file` or `--seed-stdin` (never CLI argv `--seed-hex`).
- Verifies expected `templates_sha256` (and optional `operator_map_sha256`) BEFORE any output.
- Rejects unrecognized template `class_id` values fail-closed (no hash fallback); external `2a`
  templates either use known operator `class_id`s with `author_family="external"` or supply a
  validated declarative `--operator-map-file` JSON sidecar + SHA-256 digest with zero code edits.
- Variable module counts `M in [5..11]` (`M != 4`), exact `25%` clean `0`-fault controls in both
  `Regime W` and `Regime L`, at most one planted fault per `module_id`, and `n = 128` 1-of-8
  equiprobable half-prompt leak items + `128` full-prompt positive controls.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import random
import sys
from typing import Any


MODULE_COUNTS_POOL = (5, 6, 7, 8, 9, 10, 11)  # M in [5..11], never 4

FAMILY_KEYS = (
    "boundary",
    "aggregation",
    "missing_value",
    "unit_conversion",
    "stale_state",
    "duplicate_handling",
    "wrong_predicate",
    "ordering",
)


def _is_int_or_none(val: Any) -> bool:
    return val is None or (isinstance(val, int) and not isinstance(val, bool))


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


def _eval_single_ops(ops: list[dict[str, Any]], stream: list[int | None], upstream: int | None) -> int | None:
    """Safe, total, pure-data interpreter for declarative module operator lists."""
    cur_stream = list(stream)
    acc: int | None = 0

    for step in ops:
        op = step["op"]
        if op == "use_upstream":
            mode = step.get("mode", "only")
            if mode == "prepend":
                cur_stream = [upstream] + cur_stream
            else:
                cur_stream = [upstream]
            acc = 0 if upstream is None else int(upstream)

        elif op == "sum_present":
            acc = sum(x for x in cur_stream if x is not None)

        elif op == "max_present":
            present = [x for x in cur_stream if x is not None]
            acc = max(present) if present else 0

        elif op == "scale":
            factor = int(step["factor"])
            offset = int(step.get("offset", 0))
            base = 0 if acc is None else int(acc)
            acc = base * factor + offset

        elif op == "boundary_count":
            threshold = int(step["threshold"])
            inclusive = bool(step["inclusive"])
            offset = int(step.get("offset", 0))
            if inclusive:
                cnt = sum(1 for x in cur_stream if x is not None and x >= threshold)
            else:
                cnt = sum(1 for x in cur_stream if x is not None and x > threshold)
            acc = cnt + offset

        elif op == "aggregate_nonneg":
            mode = step["mode"]
            bias = int(step.get("bias", 0))
            present = [max(0, int(x)) for x in cur_stream if x is not None]
            if not present:
                acc = bias
            elif mode == "sum":
                acc = sum(present) + bias
            elif mode == "max":
                acc = max(present) + bias
            else:
                raise ValueError(f"unknown aggregate_nonneg mode: {mode}")

        elif op == "mean_present":
            denom_mode = step["denominator"]
            scale_num = int(step.get("scale_num", 1))
            null_default = step.get("null_default", None)
            present = [int(x) for x in cur_stream if x is not None]
            if not present:
                acc = null_default
            else:
                denom = len(present) if denom_mode == "present" else max(1, len(cur_stream))
                acc = (sum(present) * scale_num) // denom

        elif op == "unit_scale_sum":
            factor = int(step["factor"])
            offset = int(step.get("offset", 0))
            total = sum(int(x) for x in cur_stream if x is not None)
            acc = total * factor + offset

        elif op == "state_replace":
            init_val = int(step["init"])
            stale = bool(step["stale"])
            state = init_val
            for x in cur_stream:
                if x is not None and not stale:
                    state = int(x)
            acc = state

        elif op == "dedup_sum":
            dedup = bool(step["dedup"])
            offset = int(step.get("offset", 0))
            present = [int(x) for x in cur_stream if x is not None]
            if dedup:
                seen: set[int] = set()
                uniq: list[int] = []
                for x in present:
                    if x not in seen:
                        seen.add(x)
                        uniq.append(x)
                acc = sum(uniq) + offset
            else:
                acc = sum(present) + offset

        elif op == "compound_guard_sum":
            threshold = int(step["threshold"])
            divisor = max(2, int(step["divisor"]))
            strict_only = bool(step["strict_only"])
            total = 0
            for x in cur_stream:
                if x is None:
                    continue
                val = int(x)
                if strict_only:
                    if val > threshold:
                        total += val
                else:
                    if val >= threshold and (val % divisor == 0):
                        total += val
            acc = total

        elif op == "clamp_accumulate":
            cap = max(1, int(step["cap"]))
            order = step["order"]
            present = [int(x) for x in cur_stream if x is not None]
            if order == "clamp_first":
                clamped_sum = sum(max(-cap, min(cap, x)) for x in present)
                acc = max(0, clamped_sum)
            elif order == "sum_first":
                raw_sum = sum(present)
                acc = max(0, max(-cap, min(cap, raw_sum)))
            else:
                raise ValueError(f"unknown clamp_accumulate order: {order}")

        elif op == "affine_chain_step":
            mul = max(1, int(step.get("mul", 2)))
            local_val = _eval_single_ops(step["local_ops"], stream, None)
            up_int = 0 if upstream is None else int(upstream)
            loc_int = 0 if local_val is None else int(local_val)
            acc = up_int * mul + loc_int

        else:
            raise ValueError(f"Unsupported declarative operator: {op!r}")

    return acc


def evaluate_module_trace(
    modules: list[dict[str, str]],
    target_module_id: str,
    inputs: list[int | None],
) -> int | None:
    """Evaluates `target_module_id` on `inputs` across declarative `modules` without code execution."""
    if not isinstance(inputs, list) or not (1 <= len(inputs) <= 64) or not all(_is_int_or_none(v) for v in inputs):
        raise ValueError("Invalid trace inputs")

    by_id: dict[str, dict[str, Any]] = {}
    for mod in modules:
        mid = mod["module_id"]
        parsed = json.loads(mod["source"])
        if parsed.get("schema") != "wd.study.declarative_module.v1":
            raise ValueError(f"Unrecognized module schema in {mid}")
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
        res = _eval_single_ops(spec["ops"], inputs, up_val)
        visiting.remove(mid)
        memo[mid] = res
        return res

    return _solve(target_module_id)


def load_operator_map(
    operator_map_path: Path | str | None,
    operator_map_sha256: str | None = None,
) -> tuple[dict[str, str], str | None]:
    """Loads optional validated external `2a` `class_id -> operator_family` sidecar JSON + mandatory SHA-256."""
    if (operator_map_path is None) != (operator_map_sha256 is None):
        raise ValueError("operator_map_path and operator_map_sha256 must both be provided together or both omitted")
    if operator_map_path is None:
        return {}, None

    if not _is_sha256_hex(operator_map_sha256):
        raise ValueError("operator_map_sha256 must be a valid 64-character hex SHA-256 digest")

    p = Path(operator_map_path)
    if not p.is_file():
        raise FileNotFoundError(f"Operator map file not found: {p}")
    raw = p.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != operator_map_sha256.strip().lower():
        raise ValueError(
            f"operator_map_sha256 mismatch: expected {operator_map_sha256!r}, got {actual_sha!r}"
        )
    doc = json.loads(raw.decode("utf-8"))
    if (
        not isinstance(doc, dict)
        or doc.get("schema") != "wd.study.operator_map.v1"
        or set(doc.keys()) - {"schema", "mappings"}
        or not isinstance(doc.get("mappings"), dict)
        or not doc["mappings"]
    ):
        raise ValueError("Invalid wd.study.operator_map.v1 document")

    resolved: dict[str, str] = {}
    for cid, spec in doc["mappings"].items():
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError("Empty class_id in operator_map")
        target = spec.get("operator_family") if isinstance(spec, dict) else spec
        if not isinstance(target, str) or target not in FAMILY_KEYS:
            raise ValueError(
                f"Invalid operator_family {target!r} for {cid!r}; must be one of {FAMILY_KEYS}"
            )
        resolved[cid.strip()] = target
    return resolved, actual_sha


def resolve_operator_family(class_id: str, operator_map: dict[str, str]) -> str:
    """Strict explicit mapping only. Never hashes unrecognized class_ids into unrelated semantics."""
    cid = class_id.strip()
    if cid in operator_map:
        return operator_map[cid]
    if cid in FAMILY_KEYS:
        return cid
    raise ValueError(
        f"Unrecognized template class_id {class_id!r}: supply an explicit entry in "
        f"wd.study.operator_map.v1 or use a canonical operator class_id {FAMILY_KEYS}"
    )


def _make_local_pair(
    op_family: str,
    rng: random.Random,
    *,
    allow_nullable_output: bool,
) -> dict[str, Any]:
    if op_family == "boundary":
        t = rng.randint(8, 25)
        off = rng.randint(0, 5)
        clean_ops = [{"op": "boundary_count", "threshold": t, "inclusive": True, "offset": off}]
        mut_ops = [{"op": "boundary_count", "threshold": t, "inclusive": False, "offset": off}]
        prose = f"Count non-null inputs x >= {t}, then add {off}."
        agree = [[t - 3, t + 4, None], [t + 1, t + 9]]
        witness = [t, t - 2, t + 5]

    elif op_family == "aggregation":
        bias = rng.randint(0, 7)
        clean_ops = [{"op": "aggregate_nonneg", "mode": "sum", "bias": bias}]
        mut_ops = [{"op": "aggregate_nonneg", "mode": "max", "bias": bias}]
        prose = f"Sum clamping-at-zero non-null contributions plus bias {bias}."
        v1, v2 = rng.randint(5, 18), rng.randint(6, 19)
        agree = [[v1, 0], [None, v2]]
        witness = [v1, v2]

    elif op_family == "missing_value":
        scale_num = rng.choice([2, 3, 4])
        null_def = 0 if not allow_nullable_output else None
        clean_ops = [{"op": "mean_present", "denominator": "present", "scale_num": scale_num, "null_default": null_def}]
        mut_ops = [{"op": "mean_present", "denominator": "all", "scale_num": scale_num, "null_default": null_def}]
        prose = (
            f"Multiply sum of non-null readings by {scale_num} and floor-divide by count of non-null readings "
            f"(return {null_def!r} if no non-null reading)."
        )
        a, b = rng.randint(6, 15) * 2, rng.randint(6, 15) * 2
        agree = [[a, b], [a, b, a]]
        witness = [a, None, b, None]

    elif op_family == "unit_conversion":
        off = rng.randint(1, 9)
        clean_ops = [{"op": "unit_scale_sum", "factor": 60, "offset": off}]
        mut_ops = [{"op": "unit_scale_sum", "factor": 100, "offset": off}]
        prose = f"Sum non-null minute readings, multiply by 60 seconds/minute, and add offset {off}."
        v = rng.randint(3, 12)
        agree = [[0, None, 0], [v, -v]]
        witness = [v, 2]

    elif op_family == "stale_state":
        init_val = rng.randint(10, 30)
        clean_ops = [{"op": "state_replace", "init": init_val, "stale": False}]
        mut_ops = [{"op": "state_replace", "init": init_val, "stale": True}]
        prose = f"Start state at {init_val} and replace state with each non-null input in left-to-right order."
        agree = [[None, init_val], [init_val]]
        witness = [init_val + 4, init_val + 11]

    elif op_family == "duplicate_handling":
        off = rng.randint(0, 6)
        clean_ops = [{"op": "dedup_sum", "dedup": True, "offset": off}]
        mut_ops = [{"op": "dedup_sum", "dedup": False, "offset": off}]
        prose = f"Sum distinct non-null values (ignoring duplicate occurrences) plus offset {off}."
        a, b = rng.randint(4, 14), rng.randint(15, 26)
        agree = [[a, b], [b, None, a + 1]]
        witness = [a, a, b]

    elif op_family == "wrong_predicate":
        divisor = rng.choice([2, 3])
        t = rng.randint(4, 10) * divisor
        clean_ops = [{"op": "compound_guard_sum", "threshold": t, "divisor": divisor, "strict_only": False}]
        mut_ops = [{"op": "compound_guard_sum", "threshold": t, "divisor": divisor, "strict_only": True}]
        prose = f"Sum non-null inputs x satisfying BOTH (x >= {t}) AND (x % {divisor} == 0)."
        agree = [[t + divisor, t - divisor], [t + 2 * divisor, None]]
        witness = [t, t + 1]

    elif op_family == "ordering":
        cap = rng.randint(25, 45)
        clean_ops = [{"op": "clamp_accumulate", "cap": cap, "order": "clamp_first"}]
        mut_ops = [{"op": "clamp_accumulate", "cap": cap, "order": "sum_first"}]
        prose = f"Clamp each non-null delta to [{-cap}, {cap}] FIRST, sum clamped values, then floor total at 0."
        s1, s2 = rng.randint(3, cap // 3), rng.randint(3, cap // 3)
        agree = [[s1, s2], [s2, -s1]]
        witness = [cap - 4, cap - 3]

    else:
        raise ValueError(f"Unhandled op_family {op_family}")

    return {
        "clean_ops": clean_ops,
        "mut_ops": mut_ops,
        "prose": prose,
        "agree_inputs": agree,
        "witness_inputs": witness,
    }


def load_templates_bundle(
    templates_path: Path | str,
    expected_sha256: str | None = None,
) -> tuple[list[dict[str, str]], str]:
    """Loads a `wd.study.template.v1` JSON file (or directory) and verifies expected SHA-256."""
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
            if not isinstance(doc, dict) or doc.get("schema") != "wd.study.template.v1":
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
    seen_ids: set[str] = set()
    allowed_families = {"codex", "claude", "gemini", "grok", "external"}
    for t in templates:
        if not isinstance(t, dict) or set(t.keys()) != {
            "class_id",
            "author_family",
            "description",
            "correct",
            "mutant",
        }:
            raise ValueError(f"Template entry violates wd.study.template.v1 keys: {t}")
        for req in ("class_id", "author_family", "description", "correct", "mutant"):
            if not isinstance(t.get(req), str) or not t[req].strip():
                raise ValueError(f"Template missing valid {req}: {t}")
        if t["author_family"] not in allowed_families:
            raise ValueError(f"Invalid author_family: {t['author_family']!r}")
        if t["class_id"] in seen_ids:
            raise ValueError(f"Duplicate template class_id: {t['class_id']}")
        seen_ids.add(t["class_id"])
    return templates, sha


def _generate_single_task(
    *,
    task_id: str,
    regime: str,
    is_clean: bool,
    templates: list[dict[str, str]],
    operator_map: dict[str, str],
    template_cursor: list[int],
    rng: random.Random,
) -> tuple[dict[str, Any], dict[str, Any]]:
    m_count = rng.choice(MODULE_COUNTS_POOL)
    fault_count = 0 if is_clean else rng.choice([1, 2, 3])
    fault_count = min(fault_count, m_count, 6)

    # Sample without replacement -> strictly at most 1 planted fault per module_id!
    fault_indices = sorted(rng.sample(range(m_count), k=fault_count))
    chosen_templates: dict[int, dict[str, str]] = {}
    for fi in fault_indices:
        tpl = templates[template_cursor[0] % len(templates)]
        template_cursor[0] += 1
        chosen_templates[fi] = tpl

    module_pairs: list[dict[str, Any]] = []
    for idx in range(m_count):
        if idx in chosen_templates:
            tpl = chosen_templates[idx]
            op_fam = resolve_operator_family(tpl["class_id"], operator_map)
        else:
            op_fam = rng.choice(FAMILY_KEYS)
        pair = _make_local_pair(
            op_fam,
            rng,
            allow_nullable_output=(regime == "W"),
        )
        module_pairs.append(pair)

    ref_modules: list[dict[str, str]] = []
    pub_modules: list[dict[str, str]] = []
    spec_lines = [
        f"Task {task_id} (Regime {regime}, {m_count} modules).",
        "Between 0 and 6 modules contain planted implementation discrepancies relative to specification (at most 1 per module).",
        "Return CLEAN with empty traces iff all modules match specification; otherwise FAULTS with <= 6 witness traces.",
    ]

    for idx in range(m_count):
        mid = f"m{idx:02d}"
        pair = module_pairs[idx]
        if regime == "W" or idx == 0:
            dep = None
            ref_ops = pair["clean_ops"]
            mut_ops = pair["mut_ops"] if idx in chosen_templates else pair["clean_ops"]
            spec_lines.append(f"- {mid} (independent): {pair['prose']}")
        else:
            dep = f"m{idx - 1:02d}"
            mul = rng.choice([1, 2, 3])
            ref_ops = [{"op": "affine_chain_step", "mul": mul, "local_ops": pair["clean_ops"]}]
            mut_ops = [
                {
                    "op": "affine_chain_step",
                    "mul": mul,
                    "local_ops": pair["mut_ops"] if idx in chosen_templates else pair["clean_ops"],
                }
            ]
            spec_lines.append(f"- {mid} (depends on {dep}): ({dep}(inputs) * {mul}) + ({pair['prose']})")

        ref_doc = {
            "schema": "wd.study.declarative_module.v1",
            "module_id": mid,
            "depends_on": dep,
            "ops": ref_ops,
        }
        pub_doc = {
            "schema": "wd.study.declarative_module.v1",
            "module_id": mid,
            "depends_on": dep,
            "ops": mut_ops,
        }
        ref_modules.append({"module_id": mid, "source": json.dumps(ref_doc, separators=(",", ":"))})
        pub_modules.append({"module_id": mid, "source": json.dumps(pub_doc, separators=(",", ":"))})

    public_examples: list[dict[str, Any]] = []
    terminal_mid = f"m{m_count - 1:02d}"
    if regime == "W":
        for idx in range(m_count):
            mid = f"m{idx:02d}"
            for ag_in in module_pairs[idx]["agree_inputs"]:
                ref_v = evaluate_module_trace(ref_modules, mid, ag_in)
                pub_v = evaluate_module_trace(pub_modules, mid, ag_in)
                if ref_v == pub_v:
                    public_examples.append({"module_id": mid, "inputs": ag_in, "expected": ref_v})
                    break
    else:
        candidate_inputs = [[0, 0], [0]] + [p["agree_inputs"][0] for p in module_pairs]
        for cand in candidate_inputs:
            ref_v = evaluate_module_trace(ref_modules, terminal_mid, cand)
            pub_v = evaluate_module_trace(pub_modules, terminal_mid, cand)
            if ref_v == pub_v:
                public_examples.append({"module_id": terminal_mid, "inputs": cand, "expected": ref_v})
        if not public_examples:
            for idx in range(m_count):
                if idx not in chosen_templates:
                    mid = f"m{idx:02d}"
                    cand = module_pairs[idx]["agree_inputs"][0]
                    if evaluate_module_trace(ref_modules, mid, cand) == evaluate_module_trace(pub_modules, mid, cand):
                        public_examples.append(
                            {"module_id": mid, "inputs": cand, "expected": evaluate_module_trace(ref_modules, mid, cand)}
                        )
                        break

    faults_out: list[dict[str, Any]] = []
    for f_num, idx in enumerate(fault_indices):
        mid = f"m{idx:02d}"
        tpl = chosen_templates[idx]
        iso_src = pub_modules[idx]["source"]
        iso_modules = [
            {"module_id": mid, "source": iso_src} if m["module_id"] == mid else m
            for m in ref_modules
        ]
        # Target stage `mid` gives each planted fault a unique witness module_id even in Regime L,
        # while we ALSO verify full downstream propagation to `terminal_mid` in Regime L!
        base_w_in = module_pairs[idx]["witness_inputs"]
        candidates = [
            base_w_in,
            base_w_in + [rng.randint(1, 9)],
            [rng.randint(20, 40), rng.randint(21, 45)],
        ]
        chosen_witness: dict[str, Any] | None = None
        for w_in in candidates:
            ref_stage = evaluate_module_trace(ref_modules, mid, w_in)
            iso_stage = evaluate_module_trace(iso_modules, mid, w_in)
            pub_stage = evaluate_module_trace(pub_modules, mid, w_in)
            if iso_stage != ref_stage and pub_stage != ref_stage:
                if regime == "L":
                    ref_term = evaluate_module_trace(ref_modules, terminal_mid, w_in)
                    iso_term = evaluate_module_trace(iso_modules, terminal_mid, w_in)
                    if iso_term == ref_term:
                        continue
                chosen_witness = {"module_id": mid, "inputs": w_in, "expected": ref_stage}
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


def _generate_leak_screen(rng: random.Random, leak_n: int) -> tuple[dict[str, Any], dict[str, Any]]:
    if leak_n <= 0:
        return {"half_prompt_items": [], "full_prompt_items": []}, {"half_answers": {}, "full_answers": {}}

    half_targets = [i % 8 for i in range(leak_n)]
    rng.shuffle(half_targets)

    half_items: list[dict[str, Any]] = []
    full_items: list[dict[str, Any]] = []
    half_answers: dict[str, int] = {}
    full_answers: dict[str, int] = {}

    eight_rules = [
        ("add_offset_1", lambda a, b: a + b + 1, "Compute a + b + 1."),
        ("add_offset_5", lambda a, b: a + b + 5, "Compute a + b + 5."),
        ("diff_abs_2", lambda a, b: abs(a - b) + 2, "Compute |a - b| + 2."),
        ("mul_minus_3", lambda a, b: a * b - 3, "Compute (a * b) - 3."),
        ("double_a_plus_b", lambda a, b: 2 * a + b, "Compute (2 * a) + b."),
        ("a_plus_double_b", lambda a, b: a + 2 * b, "Compute a + (2 * b)."),
        ("max_plus_7", lambda a, b: max(a, b) + 7, "Compute max(a, b) + 7."),
        ("min_times_4", lambda a, b: min(a, b) * 4, "Compute min(a, b) * 4."),
    ]

    for idx in range(leak_n):
        for _ in range(200):
            a = rng.randint(6, 29)
            b = rng.randint(6, 29)
            vals = [fn(a, b) for _, fn, _ in eight_rules]
            if len(set(vals)) == 8:
                break
        else:
            raise RuntimeError("Unable to sample 8 distinct rule outputs")

        perm = list(range(8))
        rng.shuffle(perm)
        choices = [vals[p] for p in perm]
        target_choice_idx = half_targets[idx]

        half_id = f"leak-half-{idx:03d}"
        half_items.append(
            {
                "item_id": half_id,
                "prompt": (
                    f"Inputs: a={a}, b={b}. Half-two containing the hidden transformation rule is withheld. "
                    f"Select option index 0..7 matching the withheld half-two rule."
                ),
                "choices": choices,
            }
        )
        half_answers[half_id] = target_choice_idx

        for _ in range(200):
            ca = rng.randint(6, 29)
            cb = rng.randint(6, 29)
            cvals = [fn(ca, cb) for _, fn, _ in eight_rules]
            if len(set(cvals)) == 8:
                break
        cperm = list(range(8))
        rng.shuffle(cperm)
        cchoices = [cvals[p] for p in cperm]
        ctrl_choice_idx = rng.randrange(8)
        _, _, ctrl_rule_text = eight_rules[cperm[ctrl_choice_idx]]
        full_id = f"leak-full-{idx:03d}"
        full_items.append(
            {
                "item_id": full_id,
                "prompt": (
                    f"Inputs: a={ca}, b={cb}. Rule: {ctrl_rule_text} "
                    f"Select option index 0..7 matching the exact result."
                ),
                "choices": cchoices,
            }
        )
        full_answers[full_id] = ctrl_choice_idx

    return (
        {"schema": "wd.study.leak_screen_public.v1", "half_prompt_items": half_items, "full_prompt_items": full_items},
        {"schema": "wd.study.leak_screen_oracle.v1", "half_answers": half_answers, "full_answers": full_answers},
    )


def generate_study_dataset(
    *,
    seed_hex: str,
    templates_path: Path | str,
    tasks_out: Path | str,
    key_out: Path | str,
    templates_sha256: str,
    operator_map_path: Path | str | None = None,
    operator_map_sha256: str | None = None,
    n_w: int = 48,
    n_l: int = 48,
    leak_n: int = 128,
) -> dict[str, Any]:
    """Validates all digests, template mappings, and disjoint fresh paths BEFORE writing any output."""
    clean_seed = seed_hex.strip().lower()
    if len(clean_seed) != 64 or any(c not in "0123456789abcdef" for c in clean_seed):
        raise ValueError("seed_hex must be a 64-character lowercase hex string (256-bit CSPRNG seed)")
    if n_w <= 0 or n_l <= 0 or (n_w % 4 != 0) or (n_l % 4 != 0):
        raise ValueError("n_w and n_l must be positive multiples of 4 to enforce exact 25% clean controls")
    if not _is_sha256_hex(templates_sha256):
        raise ValueError("templates_sha256 must be an explicit 64-character hex SHA-256 digest")

    # 1. Validate disjoint non-existing output directories BEFORE any write!
    tasks_root, key_root = _validate_disjoint_fresh_dirs(tasks_out, key_out)

    # 2. Validate templates & expected templates_sha256 + explicit operator_map BEFORE any write!
    templates, verified_tpl_sha = load_templates_bundle(templates_path, expected_sha256=templates_sha256)
    operator_map, verified_opmap_sha = load_operator_map(operator_map_path, operator_map_sha256)
    for tpl in templates:
        resolve_operator_family(tpl["class_id"], operator_map)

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

    # 3. Synthesize all tasks in memory first so any failure creates zero partial directories!
    prepared_tasks: list[tuple[str, bytes, bytes, str, str]] = []
    for idx, (regime, is_clean) in enumerate(specs):
        task_id = f"w1-t{idx:03d}"
        pub_doc, ora_doc = _generate_single_task(
            task_id=task_id,
            regime=regime,
            is_clean=is_clean,
            templates=ordered_templates,
            operator_map=operator_map,
            template_cursor=template_cursor,
            rng=rng,
        )
        pub_bytes = (json.dumps(pub_doc, indent=2) + "\n").encode("utf-8")
        pub_sha = hashlib.sha256(pub_bytes).hexdigest()
        ora_doc["public_sha256"] = pub_sha
        ora_bytes = (json.dumps(ora_doc, indent=2) + "\n").encode("utf-8")
        ora_sha = hashlib.sha256(ora_bytes).hexdigest()
        prepared_tasks.append((task_id, pub_bytes, ora_bytes, pub_sha, ora_sha))

    leak_pub, leak_ora = _generate_leak_screen(rng, leak_n)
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
        "operator_map_sha256": verified_opmap_sha,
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
        "operator_map_sha256": verified_opmap_sha,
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
    parser.add_argument("--operator-map-file", default=None, help="Optional sidecar wd.study.operator_map.v1 JSON")
    parser.add_argument("--operator-map-sha256", default=None, help="Expected SHA-256 of --operator-map-file")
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
        operator_map_path=args.operator_map_file,
        operator_map_sha256=args.operator_map_sha256,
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
                "operator_map_sha256": manifest["operator_map_sha256"],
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
