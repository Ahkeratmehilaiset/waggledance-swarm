# SPDX-License-Identifier: Apache-2.0
"""P0.1: bounded independent arithmetic check for solver answers."""

from __future__ import annotations

import builtins
import math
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


def test_match_exact_or_correct_six_digit_rounding_only():
    assert ic.answers_match(Fraction(10), Fraction(10))
    assert not ic.answers_match(Fraction(10), Fraction(1000001, 100000))
    assert ic.answers_match(Fraction(10, 3), Fraction(333333, 100000))
    assert not ic.answers_match(Fraction(10, 3), Fraction(3334, 1000))
    # no relative tolerance: a value inside 5e-6 that is not the rounding fails
    assert not ic.answers_match(Fraction(1, 8), Fraction(1250006, 10_000_000))
    assert not ic.answers_match(Fraction(2, 3), Fraction(666666, 1_000_000))
    assert not ic.answers_match(Fraction(10, 3), Fraction(3333333, 1_000_000))


@pytest.mark.parametrize(
    "value, digits, expected",
    [
        (Fraction(10, 3), 6, Fraction(333333, 100000)),
        (Fraction(2, 3), 6, Fraction(666667, 1000000)),
        (Fraction(-2, 3), 6, Fraction(-666667, 1000000)),
        (Fraction(1, 10 ** 16), 6, Fraction(1, 10 ** 16)),
        (Fraction(1234565, 1000000), 6, Fraction(123456, 100000)),   # half to even
        (Fraction(1234575, 1000000), 6, Fraction(123458, 100000)),
        (Fraction(9999995, 10000000), 6, Fraction(1)),
        (Fraction(0), 6, Fraction(0)),
    ],
)
def test_round_significant_exact(value, digits, expected):
    assert ic.round_significant(value, digits) == expected


# -- precision corrections (Lead v3 probes) --------------------------------


@pytest.mark.parametrize(
    "query, value, status, expected",
    [
        ("1 / 8", "0.1250006", ic.CONTRADICTED, "0.125"),
        ("1 / 8", "0.125", ic.CONFIRMED, "0.125"),
        ("1 / 8", 0.125, ic.CONFIRMED, "0.125"),
        ("10000000000000000.1 - 10000000000000000", "0", ic.CONTRADICTED, "0.1"),
        ("10000000000000000.1 - 10000000000000000", "0.1", ic.CONFIRMED, "0.1"),
        ("1.0000000000000001 - 1", "0", ic.CONTRADICTED, "1e-16"),
        ("1.0000000000000001 - 1", "1e-16", ic.CONFIRMED, "1e-16"),
        ("2/3", "0.666667", ic.CONFIRMED, "0.666667"),
        ("2/3", "0.666666", ic.CONTRADICTED, "0.666667"),
        ("2/3", "0.6666667", ic.CONTRADICTED, "0.666667"),
        ("0.1 + 0.2", "0.3", ic.CONFIRMED, "0.3"),
        ("7 - 7", "0", ic.CONFIRMED, "0"),
        ("7 - 7", "0.0", ic.CONFIRMED, "0"),
        ("7 - 7", "1e-7", ic.CONTRADICTED, "0"),
        ("1.0000005 * 1", "1", ic.CONFIRMED, "1"),
        ("1.0000005 * 1", "1.00001", ic.CONTRADICTED, "1"),
        # exact value 1.000005 is a six-digit rounding tie: only exact
        # confirms, the two adjacent roundings stay unverified, anything
        # else is contradicted
        ("1.000005 * 1", "1.000005", ic.CONFIRMED, "1"),
        ("1.000005 * 1", "1", ic.UNSUPPORTED, "1"),
        ("1.000005 * 1", "1.00000", ic.UNSUPPORTED, "1"),
        ("1.000005 * 1", "1.00001", ic.UNSUPPORTED, "1"),
        ("1.000005 * 1", 1, ic.UNSUPPORTED, "1"),
        ("1.000005 * 1", "999", ic.CONTRADICTED, "1"),
        ("1.000005 * 1", 999, ic.CONTRADICTED, "1"),
        ("1.000005 * 1", "1.00002", ic.CONTRADICTED, "1"),
        ("1.000005 * 1", "0.99999", ic.CONTRADICTED, "1"),
        ("1.000005 * 1", "-1", ic.CONTRADICTED, "1"),
        # negative tie
        ("-1.000005 * 1", "-1", ic.UNSUPPORTED, "-1"),
        ("-1.000005 * 1", "-1.00001", ic.UNSUPPORTED, "-1"),
        ("-1.000005 * 1", "999", ic.CONTRADICTED, "-1"),
        ("-1.000005 * 1", "1", ic.CONTRADICTED, "-1"),
        # decade crossing: 9.999995 lies between 9.99999 and 10.0000
        ("9.999995 * 1", "10", ic.UNSUPPORTED, "10"),
        ("9.999995 * 1", "9.99999", ic.UNSUPPORTED, "10"),
        ("9.999995 * 1", "9.999995", ic.CONFIRMED, "10"),
        ("9.999995 * 1", "0", ic.CONTRADICTED, "10"),
        ("9.999995 * 1", "10.0001", ic.CONTRADICTED, "10"),
        ("9.999995 * 1", "9.99998", ic.CONTRADICTED, "10"),
        # small exponent: tie at 1.000005e-7
        ("0.0000001000005 * 1", "1e-7", ic.UNSUPPORTED, "1e-07"),
        ("0.0000001000005 * 1", "1.00001e-7", ic.UNSUPPORTED, "1e-07"),
        ("0.0000001000005 * 1", "1e-6", ic.CONTRADICTED, "1e-07"),
    ],
)
def test_precision_cases(query, value, status, expected):
    verdict = ic.check_math_query(query, value)
    assert verdict.status == status, verdict
    assert verdict.expected == expected


@pytest.mark.parametrize(
    "expected, roundings",
    [
        (Fraction(1000005, 1000000), {Fraction(1), Fraction(100001, 100000)}),
        (Fraction(-1000005, 1000000), {Fraction(-1), Fraction(-100001, 100000)}),
        (Fraction(9999995, 1000000), {Fraction(999999, 100000), Fraction(10)}),
        (Fraction(2, 3), set()),
        (Fraction(0), set()),
    ],
)
def test_boundary_roundings_are_the_two_adjacent_values(expected, roundings):
    assert ic._boundary_roundings(expected) == roundings


def test_wrong_answer_near_a_boundary_is_rejected_by_the_verifier():
    from waggledance.core.reasoning.verifier import Verifier

    verifier = Verifier()
    for value, passed, unverified, first_stop in (
        ("999", False, False, "wrong result"),
        ("1", False, True, "unverified"),
        ("1.000005", True, False, None),
    ):
        envelope = verifier.verify_simple({"success": True, "value": value},
                                          ["success", "value"])
        combined = verifier.apply_independent_check(
            envelope, ic.check_math_query("1.000005 * 1", value))
        assert combined.passed is passed
        assert combined.unverified is unverified
        assert combined.details.get("first_stop") == first_stop


def test_float_answers_exact_double_noise_and_wrong():
    model = {"formulas": [{"formula": "10 / 3"}]}
    assert ic.check_symbolic_model(model, 10 / 3).status == ic.CONFIRMED
    one_ulp_off = 3.333333333333333
    assert one_ulp_off != 10 / 3
    assert ic.check_symbolic_model(model, one_ulp_off).status == ic.UNSUPPORTED
    assert ic.check_symbolic_model(model, 3.33333).status == ic.CONTRADICTED
    assert ic.check_symbolic_model(model, 3.4).status == ic.CONTRADICTED


# -- bounds checked before Decimal / Fraction --------------------------------


def test_literal_length_boundary():
    assert ic.evaluate_arithmetic("1" * 40) == int("1" * 40)
    with pytest.raises(ValueError, match="unsupported: literal outside bounds"):
        ic.evaluate_arithmetic("1" * 41)
    assert ic.evaluate_arithmetic("0." + "1" * 38) == Fraction(int("1" * 38), 10 ** 38)
    with pytest.raises(ValueError, match="unsupported: literal outside bounds"):
        ic.evaluate_arithmetic("0." + "1" * 39)


@pytest.mark.parametrize(
    "value, kind",
    [
        ("1" * 40, ic.NUMBER),
        ("1" * 41, ic.OUT_OF_BOUNDS),
        ("0." + "0" * 20 + "1" * 40, ic.NUMBER),
        ("1" * 65, ic.OUT_OF_BOUNDS),
        ("1e60", ic.NUMBER),
        ("1e61", ic.OUT_OF_BOUNDS),
        ("1e-60", ic.NUMBER),
        ("1e-61", ic.OUT_OF_BOUNDS),
        ("1e99999", ic.NOT_A_NUMBER),
        ("1e999999999", ic.NOT_A_NUMBER),
        (10 ** 60, ic.NUMBER),
        (10 ** 60 + 1, ic.OUT_OF_BOUNDS),
        (2 ** 401, ic.OUT_OF_BOUNDS),
        (1e60, ic.NUMBER),
        (1e61, ic.OUT_OF_BOUNDS),
        (1e-61, ic.OUT_OF_BOUNDS),
        (0.0, ic.NUMBER),
        ("-0", ic.NUMBER),
        (".5", ic.NUMBER),
        ("5.", ic.NUMBER),
        (".", ic.NOT_A_NUMBER),
        ("e5", ic.NOT_A_NUMBER),
        ("+", ic.NOT_A_NUMBER),
    ],
)
def test_answer_bounds(value, kind):
    assert ic.classify_answer(value)[0] == kind


def test_out_of_bounds_answer_is_unverified_not_rejected():
    assert ic.check_math_query("2 + 2", "4" + "0" * 70).status == ic.UNSUPPORTED
    assert ic.check_math_query("2 + 2", "4e61").status == ic.UNSUPPORTED


def test_huge_exponent_text_never_builds_a_number(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("Decimal built for an unbounded answer")

    monkeypatch.setattr(ic, "Decimal", refuse)
    for text in ("1e999", "1" * 41, "9" * 65):
        assert ic.classify_answer(text)[0] in (ic.OUT_OF_BOUNDS, ic.NOT_A_NUMBER)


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


# -- magnitude-only out-of-range answers (RCO2 note on cda43142) ------------


@pytest.mark.parametrize(
    "value",
    [10 ** 61, -(10 ** 61), 2 ** 401, -(2 ** 401), 1e61, -1e61, 1e-61, -1e-61,
     "10e60", "-10e60", "0.1e-60", "-0.1e-60", "1000000000000000000000000000000000000000e30"],
)
def test_well_formed_answer_outside_range_is_contradicted(value):
    verdict = ic.check_math_query("2 + 2", value)
    assert verdict.status == ic.CONTRADICTED, verdict
    assert verdict.expected == "4"


@pytest.mark.parametrize(
    "value",
    ["1e61", "4e61", "-4e61", "1e-61", "4" + "0" * 70, "4." + "0" * 40,
     "-4." + "0" * 40, "1" * 41, "9" * 65],
)
def test_lexical_cap_answers_stay_unverified(value):
    assert ic.check_math_query("2 + 2", value).status == ic.UNSUPPORTED


def test_lexical_cap_answers_are_never_parsed(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("Decimal built for a capped answer")

    monkeypatch.setattr(ic, "Decimal", refuse)
    for text in ("1e61", "4e61", "4." + "0" * 40, "4" + "0" * 70):
        assert ic._classify(text)[2] is False


def test_classify_answer_contract_unchanged():
    assert ic.classify_answer(10 ** 61) == (ic.OUT_OF_BOUNDS, None)
    assert ic.classify_answer(1e61) == (ic.OUT_OF_BOUNDS, None)
    assert ic.classify_answer("10e60") == (ic.OUT_OF_BOUNDS, None)
    assert ic.classify_answer("1e61") == (ic.OUT_OF_BOUNDS, None)
    assert ic.classify_answer("4") == (ic.NUMBER, Fraction(4))
    assert ic.classify_answer(True) == (ic.NOT_A_NUMBER, None)
    assert ic.classify_answer(float("nan")) == (ic.NOT_A_NUMBER, None)


def test_out_of_range_expected_value_stays_unverified():
    # expected 1e61 is itself outside the answer range: nothing is rejected
    assert ic.check_math_query("10**61", 10 ** 61).status == ic.UNSUPPORTED
    assert ic.check_math_query("10**61", 1e61).status == ic.UNSUPPORTED
    assert ic.check_math_query("10**61", "10e60").status == ic.UNSUPPORTED


_OUTSIDE = 10 ** 60 + 1
_INSIDE = 10 ** 60 - 1


@pytest.mark.parametrize("expression,value", [
    ("10**60 + 1", 1e60),
    ("-(10**60 + 1)", -1e60),
    ("1 / (10**60 + 1)", 1e-60),
    ("-1 / (10**60 + 1)", -1e-60),
    ("10**60 + 1", _OUTSIDE),
    ("10**60 + 1", 10 ** 60),
    ("10**60 + 1", "1e60"),
    ("1 / (10**60 + 1)", "1e-60"),
], ids=["upper-plus-float", "upper-minus-float", "lower-plus-float", "lower-minus-float",
        "upper-exact-int", "upper-endpoint-int", "upper-endpoint-text", "lower-endpoint-text"])
def test_expected_just_outside_range_is_never_confirmed(expression, value):
    # each float here is the nearest double of the exact expected value, and
    # also of the endpoint, so a nearest-double match must not confirm it
    assert ic.check_math_query(expression, value).status == ic.UNSUPPORTED


@pytest.mark.parametrize("expression,value", [
    ("10**60", 1e60), ("-(10**60)", -1e60), ("10**60", 10 ** 60), ("10**60", "1e60"),
    ("1 / 10**60", 1e-60), ("-1 / 10**60", -1e-60), ("1 / 10**60", "1e-60"),
    ("10**60 - 1", _INSIDE), ("10**60 - 1", 1e60), ("-(10**60 - 1)", -1e60),
    ("1 / (10**60 - 1)", 1e-60), ("-1 / (10**60 - 1)", -1e-60),
    ("7 - 7", 0), ("7 - 7", 0.0),
], ids=["upper-float", "upper-minus-float", "upper-int", "upper-text",
        "lower-float", "lower-minus-float", "lower-text",
        "inside-upper-int", "inside-upper-float", "inside-upper-minus-float",
        "inside-lower-float", "inside-lower-minus-float", "zero-int", "zero-float"])
def test_endpoints_and_just_inside_still_confirm(expression, value):
    assert ic.check_math_query(expression, value).status == ic.CONFIRMED


@pytest.mark.parametrize("expression,value", [
    ("10**60 - 1", 5), ("-(10**60 - 1)", 1e60), ("1 / (10**60 - 1)", 2e-60),
    ("10**60", 1e59),
], ids=["inside-upper-wrong", "inside-upper-sign", "inside-lower-wrong", "endpoint-wrong"])
def test_wrong_answer_just_inside_range_is_still_contradicted(expression, value):
    assert ic.check_math_query(expression, value).status == ic.CONTRADICTED


@pytest.mark.parametrize("value", ["abc", True, float("nan"), float("-inf"), None, [1]])
def test_malformed_answer_for_out_of_range_expected_is_contradicted(value):
    assert ic.check_math_query("10**60 + 1", value).status == ic.CONTRADICTED
    assert ic.check_math_query("1 / (10**60 + 1)", value).status == ic.CONTRADICTED


@pytest.mark.parametrize("formula,value,status", [
    ("10**60 + 1", 1e60, "unsupported"),
    ("-(10**60 + 1)", -1e60, "unsupported"),
    ("1 / (10**60 + 1)", 1e-60, "unsupported"),
    ("-1 / (10**60 + 1)", -1e-60, "unsupported"),
    ("10**60", 1e60, "confirmed"),
    ("1 / 10**60", 1e-60, "confirmed"),
    ("10**60 - 1", 1e60, "confirmed"),
    ("10**60 - 1", 5, "contradicted"),
])
def test_closed_symbolic_formula_range_edges(formula, value, status):
    model = {"formulas": [{"formula": formula}]}
    assert ic.check_symbolic_model(model, value).status == status
    verdict = ic.check_solver_result("solve.symbolic", "edge model", {"value": value},
                                     lambda _query: model)
    assert verdict.status == status


def test_solver_result_math_range_edges():
    outside = ic.check_solver_result("solve.math", "calculate 10**60 + 1", {"value": 1e60})
    assert outside.status == ic.UNSUPPORTED
    assert outside.reason.endswith("expected value outside bounds")
    endpoint = ic.check_solver_result("solve.math", "calculate 10**60", {"value": 1e60})
    assert endpoint.status == ic.CONFIRMED


def test_float_noise_at_the_range_edges_stays_unverified():
    below_edge = math.nextafter(1e-60, 0.0)
    assert ic.check_math_query("1 / 10**60", below_edge).status == ic.UNSUPPORTED
    assert ic.check_math_query("1 / 10**60", 1e-60).status == ic.CONFIRMED
    above_edge = math.nextafter(1e60, math.inf)
    assert ic.check_math_query("10**60", above_edge).status == ic.UNSUPPORTED
    assert ic.check_math_query("10**60", 1e60).status == ic.CONFIRMED
    # zero: a subnormal within 4 ulps is noise, a clearly nonzero value is not
    assert ic.check_math_query("7 - 7", 5e-324).status == ic.UNSUPPORTED
    assert ic.check_math_query("7 - 7", 1e-61).status == ic.CONTRADICTED
    assert ic.check_math_query("7 - 7", 0.0).status == ic.CONFIRMED


def test_bool_and_nonfinite_answers_still_contradicted():
    for value in (True, False, float("nan"), float("inf"), "-Infinity"):
        assert ic.check_math_query("2 + 2", value).status == ic.CONTRADICTED


def test_out_of_range_answer_gets_negative_verifier_outcome():
    from waggledance.core.reasoning.verifier import Verifier

    verifier = Verifier()
    for value, passed, unverified, first_stop in (
        (10 ** 61, False, False, "wrong result"),
        (1e61, False, False, "wrong result"),
        ("10e60", False, False, "wrong result"),
        ("1e61", False, True, "unverified"),
        ("4", True, False, None),
    ):
        envelope = verifier.verify_simple({"success": True, "value": value},
                                          ["success", "value"])
        combined = verifier.apply_independent_check(
            envelope, ic.check_math_query("2 + 2", value))
        assert combined.passed is passed, value
        assert combined.unverified is unverified, value
        assert combined.details.get("first_stop") == first_stop, value
