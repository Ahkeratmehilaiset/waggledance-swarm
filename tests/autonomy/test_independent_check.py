# SPDX-License-Identifier: Apache-2.0
"""P0.1: bounded independent arithmetic check for solver answers."""

from __future__ import annotations

import builtins
from fractions import Fraction

import pytest

from waggledance.core.reasoning import independent_check as ic


# -- restricted arithmetic ---------------------------------------------------


@pytest.mark.parametrize(
    "expression, expected",
    [
        ("2+2", Fraction(4)),
        ("(9-4)*2", Fraction(10)),
        ("7 - 7", Fraction(0)),
        ("10/4", Fraction(5, 2)),
        ("10//4", Fraction(2)),
        ("-7//2", Fraction(-4)),
        ("10 % 3", Fraction(1)),
        ("-7 % 3", Fraction(2)),
        ("2**10", Fraction(1024)),
        ("2**-2", Fraction(1, 4)),
        ("-(3)", Fraction(-3)),
        ("0.1+0.2", Fraction(3, 10)),
        ("1500000000 - (-1500000000)", Fraction(3_000_000_000)),
    ],
)
def test_evaluate_supported(expression, expected):
    assert ic.evaluate_arithmetic(expression) == expected


@pytest.mark.parametrize(
    "expression",
    [
        "",
        "sqrt(16)",
        "abs(-1)",
        "x + 1",
        "2 ** 0.5",
        "2 ** 65",
        "10 ** 200",
        "__import__('os')",
        "[1, 2]",
        "1 if 1 else 2",
        "1 < 2",
        "1" + "+1" * 40,
        "9" * 201,
    ],
)
def test_evaluate_unsupported(expression):
    with pytest.raises(ValueError, match="unsupported"):
        ic.evaluate_arithmetic(expression)


@pytest.mark.parametrize("expression", ["1/0", "5 // 0", "5 % 0", "0 ** -1"])
def test_evaluate_undefined(expression):
    with pytest.raises(ValueError, match="undefined"):
        ic.evaluate_arithmetic(expression)


def test_no_dynamic_evaluation(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("dynamic evaluation used")

    monkeypatch.setattr(builtins, "eval", refuse)
    monkeypatch.setattr(builtins, "exec", refuse)
    assert ic.evaluate_arithmetic("(9-4)*2") == 10


# -- answer parsing and comparison -----------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        ("10", Fraction(10)), (10, Fraction(10)), (0, Fraction(0)), ("0", Fraction(0)),
        ("-2.5", Fraction(-5, 2)), (2.5, Fraction(5, 2)), ("1e3", Fraction(1000)),
    ],
)
def test_parse_answer_numbers(value, expected):
    assert ic.parse_answer(value) == expected


@pytest.mark.parametrize(
    "value", [True, False, None, "", "abc", "10 kg", "nan", "inf", float("nan"),
              float("inf"), [], {}, "1,5"],
)
def test_parse_answer_rejects(value):
    assert ic.parse_answer(value) is None


def test_match_exact_for_integers_and_six_digits_otherwise():
    assert ic.answers_match(Fraction(10), Fraction(10))
    assert not ic.answers_match(Fraction(10), Fraction(1000001, 100000))
    assert ic.answers_match(Fraction(10, 3), Fraction(333333, 100000))
    assert not ic.answers_match(Fraction(10, 3), Fraction(3334, 1000))


# -- solve.math --------------------------------------------------------------


@pytest.mark.parametrize(
    "query, value, status, expected",
    [
        ("What is 2+2?", "4", ic.CONFIRMED, "4"),
        ("calculate (9-4)*2", "10", ic.CONFIRMED, "10"),
        ("calculate (9-4)*2", "11", ic.CONTRADICTED, "10"),
        ("calculate (9-4)*2", "abc", ic.CONTRADICTED, "10"),
        ("calculate 7 - 7", "0", ic.CONFIRMED, "0"),
        ("calculate 7 - 7", 0, ic.CONFIRMED, "0"),
        ("laske 10/3", "3.33333", ic.CONFIRMED, "3.33333"),
        ("laske 10/3", "3.4", ic.CONTRADICTED, "3.33333"),
        ("calculate 2^10", "1024", ic.CONFIRMED, "1024"),
        ("calculate 1/0", "0", ic.CONTRADICTED, None),
        ("calculate sqrt(16)", "4", ic.UNSUPPORTED, None),
        ("15% of 300", "45", ic.UNSUPPORTED, None),
        ("100C to F", "212.0°F", ic.UNSUPPORTED, None),
        ("calculate 2 +", "2", ic.UNSUPPORTED, None),
        ("calculate 2,5 + 1", "3.5", ic.UNSUPPORTED, None),
        ("hello", "1", ic.UNSUPPORTED, None),
    ],
)
def test_check_math_query(query, value, status, expected):
    verdict = ic.check_math_query(query, value)
    assert verdict.status == status
    assert verdict.expected == expected


# -- solve.symbolic ------------------------------------------------------------


def test_symbolic_closed_formula_confirmed_and_contradicted():
    model = {"formulas": [{"name": "zero", "formula": "7 - 7"}]}
    assert ic.check_symbolic_model(model, 0).status == ic.CONFIRMED
    assert ic.check_symbolic_model(model, "0").status == ic.CONFIRMED
    assert ic.check_symbolic_model(model, 1).status == ic.CONTRADICTED


@pytest.mark.parametrize(
    "model",
    [
        None,
        {},
        {"formulas": []},
        {"formulas": [{"formula": "1"}, {"formula": "2"}]},
        {"variables": {"x": {}}, "formulas": [{"formula": "x * 2"}]},
        {"formulas": [{"formula": "x * 2"}]},
        {"formulas": [{"formula": "sqrt(4)"}]},
        {"formulas": ["7 - 7"]},
    ],
)
def test_symbolic_unsupported_models(model):
    assert ic.check_symbolic_model(model, 0).status == ic.UNSUPPORTED


# -- dispatcher ----------------------------------------------------------------


def test_check_solver_result_uses_trusted_inputs_only():
    seen = []

    def lookup(model_id):
        seen.append(model_id)
        return {"formulas": [{"formula": "(9 - 4) * 2"}]}

    # The result's own model_id and formulas are ignored; the query is the key.
    result = {"success": True, "value": 10, "model_id": "other",
              "formulas": ["999"]}
    verdict = ic.check_solver_result("solve.symbolic", "formula ten model", result, lookup)
    assert verdict.status == ic.CONFIRMED
    assert seen == ["formula ten model"]


def test_check_solver_result_unsupported_cases():
    assert ic.check_solver_result("solve.thermal", "q", {"value": 1}).status == ic.UNSUPPORTED
    assert ic.check_solver_result("solve.math", "calculate 2+2", {}).status == ic.UNSUPPORTED
    assert ic.check_solver_result("solve.symbolic", "m", {"value": 1}).status == ic.UNSUPPORTED

    def broken(model_id):
        raise RuntimeError("registry down")

    assert ic.check_solver_result("solve.symbolic", "m", {"value": 1}, broken).status == ic.UNSUPPORTED
