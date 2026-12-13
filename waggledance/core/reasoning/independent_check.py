# SPDX-License-Identifier: Apache-2.0
"""Independent result check for solver answers (P0.1).

A solver's ``success`` flag and ``value`` are its own report. This module
re-derives the expected value from trusted input that does not come from
the solver's result, and compares:

* ``solve.math``: the original query text, parsed by this module's own
  restricted arithmetic reader. MathSolver is never called.
* ``solve.symbolic``: the model definition read from configuration
  (``model_definition``), only when the model is one closed arithmetic
  formula. The symbolic solver is never called.

Every other case is ``unsupported``: the caller must keep the result
explicitly unverified and must not promote it.

Arithmetic is evaluated by walking a parsed syntax tree with exact
``Fraction`` values. Only number literals, ``+ - * / // % **``, unary
``+``/``-`` and parentheses are accepted, under fixed size bounds. Number
literals are read from their exact decimal text (never through a binary
float), and every literal and answer is size-checked before any
``Decimal`` or ``Fraction`` is built. Nothing is passed to ``eval``,
``exec`` or ``compile`` for execution.

An answer is confirmed only when it equals the exact value, or (for a
non-integral value) its correct rounding to six significant digits, the
format MathSolver prints; a float answer also confirms when it is the
correctly rounded double of the exact value. Near a rounding boundary,
where the solver's own float arithmetic could legitimately round either
way, an answer equal to one of the two adjacent roundings stays
unsupported (unverified) rather than being confirmed or rejected; any
other answer is contradicted. There is no relative tolerance.

Answers beyond the lexical caps (text length, digit count, exponent) are
never parsed and stay unsupported. A well-formed answer whose magnitude
alone is out of range is contradicted when the expected value is in
range (it cannot be that value), unless it is float noise at the edge.
When the exact expected value is itself outside 1e-60..1e60, no numeric
answer is confirmed or rejected: it stays unsupported, even if it equals
the nearest double of an endpoint.
"""

from __future__ import annotations

import ast
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Callable, Dict, Optional, Tuple

CONFIRMED = "confirmed"
CONTRADICTED = "contradicted"
UNSUPPORTED = "unsupported"

MAX_EXPRESSION_CHARS = 200
MAX_NODES = 64
MAX_EXPONENT = 64
MAX_RESULT_BITS = 400
MAX_LITERAL_CHARS = 40          # one number literal in an expression
MAX_ANSWER_CHARS = 64           # an answer given as text
MAX_ANSWER_DIGITS = 40          # significand digits of a text answer
MAX_ANSWER_EXPONENT = 60        # |exponent| of a text answer's e-part
MAX_ANSWER_MAGNITUDE = Fraction(10) ** 60
MIN_ANSWER_MAGNITUDE = Fraction(1, 10 ** 60)
# MathSolver prints non-integral results with six significant digits.
SIGNIFICANT_DIGITS = 6
# Relative width of the band around a rounding boundary inside which the
# solver's float arithmetic may round either way (answers there that are
# not exact stay unverified). Never used to confirm an answer.
BOUNDARY_BAND = Fraction(1, 10 ** 12)
# A float answer within this many ulps of the exact value, but not its
# correctly rounded double, is float noise: unverified, not rejected.
FLOAT_NOISE_ULPS = 4

# Query words that only announce a calculation. Anything else alphabetic
# makes the query unsupported (functions, units, conversions, percent-of).
_LEAD_PHRASES = (
    "paljonko on", "kuinka paljon", "how much", "what is", "mikä on",
    "calculate", "paljonko", "compute", "montako", "laske", "eval",
)
_ALLOWED_CHARS = re.compile(r"^[0-9.+\-*/%() ]+$")
_LITERAL = re.compile(r"\d+(\.\d*)?|\.\d+")
_TEXT_ANSWER = re.compile(r"([+-]?)(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d{1,4}))?")


@dataclass(frozen=True)
class IndependentVerdict:
    status: str                       # confirmed | contradicted | unsupported
    reason: str
    expected: Optional[str] = None    # canonical expected value, when known


class _Unsupported(Exception):
    pass


class _Undefined(Exception):
    pass


# -- restricted arithmetic -------------------------------------------------


def _number(node: ast.Constant, source: str) -> Fraction:
    """Exact value of a literal, read from its decimal text in ``source``."""
    value = node.value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Unsupported("non-numeric literal")
    lexeme = ast.get_source_segment(source, node)
    if lexeme is None or len(lexeme) > MAX_LITERAL_CHARS:
        raise _Unsupported("literal outside bounds")
    if not _LITERAL.fullmatch(lexeme):
        raise _Unsupported("literal form")
    return Fraction(Decimal(lexeme))


def _check_size(value: Fraction) -> Fraction:
    if (value.numerator.bit_length() > MAX_RESULT_BITS
            or value.denominator.bit_length() > MAX_RESULT_BITS):
        raise _Unsupported("value outside bounds")
    return value


def _evaluate(node: ast.AST, source: str) -> Fraction:
    if isinstance(node, ast.Expression):
        return _evaluate(node.body, source)
    if isinstance(node, ast.Constant):
        return _check_size(_number(node, source))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        operand = _evaluate(node.operand, source)
        return operand if isinstance(node.op, ast.UAdd) else -operand
    if isinstance(node, ast.BinOp):
        left = _evaluate(node.left, source)
        right = _evaluate(node.right, source)
        op = node.op
        if isinstance(op, ast.Add):
            return _check_size(left + right)
        if isinstance(op, ast.Sub):
            return _check_size(left - right)
        if isinstance(op, ast.Mult):
            return _check_size(left * right)
        if isinstance(op, (ast.Div, ast.FloorDiv, ast.Mod)):
            if right == 0:
                raise _Undefined("division by zero")
            if isinstance(op, ast.Div):
                return _check_size(left / right)
            if isinstance(op, ast.FloorDiv):
                return _check_size(Fraction(math.floor(left / right)))
            return _check_size(left - right * math.floor(left / right))
        if isinstance(op, ast.Pow):
            if right.denominator != 1 or abs(right.numerator) > MAX_EXPONENT:
                raise _Unsupported("exponent outside bounds")
            if left == 0 and right < 0:
                raise _Undefined("zero to a negative power")
            return _check_size(left ** int(right))
    raise _Unsupported(type(node).__name__)


def evaluate_arithmetic(expression: str) -> Fraction:
    """Exact value of a bounded arithmetic expression.

    Raises ``ValueError`` when the expression is outside the supported
    subset or its value is undefined.
    """
    text = expression.strip()
    if not text or len(text) > MAX_EXPRESSION_CHARS:
        raise ValueError("unsupported: empty or too long")
    if not _ALLOWED_CHARS.match(text):
        raise ValueError("unsupported: characters outside arithmetic")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ValueError("unsupported: not an expression") from exc
    if sum(1 for _ in ast.walk(tree)) > MAX_NODES:
        raise ValueError("unsupported: expression too large")
    try:
        return _evaluate(tree, text)
    except _Unsupported as exc:
        raise ValueError(f"unsupported: {exc}") from exc
    except _Undefined as exc:
        raise ValueError(f"undefined: {exc}") from exc


# -- answer comparison -----------------------------------------------------


NUMBER = "number"
NOT_A_NUMBER = "not_a_number"
OUT_OF_BOUNDS = "out_of_bounds"


def _in_answer_range(value: Fraction) -> bool:
    return value == 0 or MIN_ANSWER_MAGNITUDE <= abs(value) <= MAX_ANSWER_MAGNITUDE


def _classify(value: Any) -> Tuple[str, Optional[Fraction], bool]:
    """``(kind, exact value, magnitude_only)`` of a solver answer.

    ``magnitude_only`` is True when an ``out_of_bounds`` answer is a
    well-formed number whose only problem is its magnitude (an int beyond
    the bit or range limit, a float outside 1e-60..1e60, or text that
    passed the length, digit and exponent caps but parsed outside that
    range). Lexical cap failures are never parsed and are not
    magnitude-only.
    """
    if isinstance(value, bool):
        return NOT_A_NUMBER, None, False
    if isinstance(value, int):
        if value.bit_length() > MAX_RESULT_BITS:
            return OUT_OF_BOUNDS, None, True
        exact = Fraction(value)
        if _in_answer_range(exact):
            return NUMBER, exact, False
        return OUT_OF_BOUNDS, None, True
    if isinstance(value, float):
        if not math.isfinite(value):
            return NOT_A_NUMBER, None, False
        if value != 0 and not (1e-60 <= abs(value) <= 1e60):
            return OUT_OF_BOUNDS, None, True
        return NUMBER, Fraction(value), False
    if isinstance(value, str):
        text = value.strip()
        if len(text) > MAX_ANSWER_CHARS:
            return OUT_OF_BOUNDS, None, False
        match = _TEXT_ANSWER.fullmatch(text)
        if match is None or not (match.group(2) or match.group(3)):
            return NOT_A_NUMBER, None, False
        digits = (match.group(2) or "") + (match.group(3) or "")
        if len(digits.lstrip("0")) > MAX_ANSWER_DIGITS:
            return OUT_OF_BOUNDS, None, False
        if match.group(4) is not None and abs(int(match.group(4))) > MAX_ANSWER_EXPONENT:
            return OUT_OF_BOUNDS, None, False
        try:
            exact = Fraction(Decimal(text))
        except (InvalidOperation, ValueError):
            return NOT_A_NUMBER, None, False
        if _in_answer_range(exact):
            return NUMBER, exact, False
        return OUT_OF_BOUNDS, None, True
    return NOT_A_NUMBER, None, False


def classify_answer(value: Any) -> Tuple[str, Optional[Fraction]]:
    """``(kind, exact value)`` of a solver answer.

    ``kind`` is ``number``, ``not_a_number`` or ``out_of_bounds``. Length,
    digit count and exponent of a text answer are checked on the text
    itself, before any ``Decimal`` or ``Fraction`` is built.
    """
    kind, exact, _magnitude_only = _classify(value)
    return kind, exact


def parse_answer(value: Any) -> Optional[Fraction]:
    """Exact numeric value of a solver answer, or ``None``."""
    kind, exact = classify_answer(value)
    return exact if kind == NUMBER else None


def _floor_log10(value: Fraction) -> int:
    """Exact ``floor(log10(value))`` for ``value > 0``."""
    k = len(str(value.numerator)) - len(str(value.denominator))
    while Fraction(10) ** k > value:
        k -= 1
    while Fraction(10) ** (k + 1) <= value:
        k += 1
    return k


def round_significant(value: Fraction, digits: int = SIGNIFICANT_DIGITS) -> Fraction:
    """``value`` correctly rounded (half to even) to ``digits`` significant digits."""
    if value == 0:
        return value
    scale = Fraction(10) ** (digits - 1 - _floor_log10(abs(value)))
    return Fraction(round(value * scale)) / scale


def _boundary_roundings(expected: Fraction) -> frozenset:
    """The two adjacent six-digit roundings when ``expected`` is near a boundary.

    Near a rounding boundary the solver's float arithmetic may legitimately
    land on either side, so exactly these two values are plausible; an
    empty set means ``expected`` is not near a boundary. Computed exactly
    (sign, exponent and decade crossings included, e.g. 9.999995 gives
    9.99999 and 10).
    """
    if expected == 0:
        return frozenset()
    delta = abs(expected) * BOUNDARY_BAND
    low = round_significant(expected - delta)
    high = round_significant(expected + delta)
    if low == high:
        return frozenset()
    return frozenset({low, high})


def _canonical(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    # format the exactly rounded value, so a tie shows the correct rounding
    return f"{float(round_significant(value)):.6g}"


def answers_match(expected: Fraction, answer: Fraction) -> bool:
    """Exact value, or for a non-integral value its correct six-digit rounding."""
    if answer == expected:
        return True
    if expected.denominator == 1:
        return False
    return answer == round_significant(expected)


def _float_noise(expected: Fraction, value: float) -> bool:
    nearest = float(expected)
    if not math.isfinite(nearest):
        return False
    return abs(Fraction(value) - expected) <= FLOAT_NOISE_ULPS * Fraction(math.ulp(nearest))


def _compare(expected: Fraction, value: Any, source: str) -> IndependentVerdict:
    canonical = _canonical(expected)
    kind, answer, magnitude_only = _classify(value)
    if kind == OUT_OF_BOUNDS:
        if magnitude_only and _in_answer_range(expected):
            # a well-formed number whose magnitude lies outside the range
            # that contains the expected value cannot be its answer, unless
            # it is float noise at the range edge
            if isinstance(value, float) and _float_noise(expected, value):
                return IndependentVerdict(UNSUPPORTED, f"{source}: float rounding uncertain", canonical)
            return IndependentVerdict(CONTRADICTED, f"{source}: answer magnitude outside range", canonical)
        return IndependentVerdict(UNSUPPORTED, f"{source}: answer outside bounds", canonical)
    if kind == NOT_A_NUMBER or answer is None:
        return IndependentVerdict(CONTRADICTED, f"{source}: answer is not a number", canonical)
    if not _in_answer_range(expected):
        # checked before any confirmation: an exact value just outside the
        # range (10**60 + 1) shares its nearest double with the endpoint,
        # so a nearest-double match would otherwise confirm it
        return IndependentVerdict(UNSUPPORTED, f"{source}: expected value outside bounds", canonical)
    if answer == expected:
        return IndependentVerdict(CONFIRMED, source, canonical)
    if isinstance(value, float) and value == float(expected):
        return IndependentVerdict(CONFIRMED, f"{source}: nearest double", canonical)
    if isinstance(value, float) and _float_noise(expected, value):
        return IndependentVerdict(UNSUPPORTED, f"{source}: float rounding uncertain", canonical)
    if expected.denominator != 1 and answer in _boundary_roundings(expected):
        # one of the two plausible roundings near a boundary: either could be
        # the solver's correct output, so neither confirmed nor rejected
        return IndependentVerdict(UNSUPPORTED, f"{source}: answer near a rounding boundary", canonical)
    if answers_match(expected, answer) and not isinstance(value, float):
        return IndependentVerdict(CONFIRMED, f"{source}: six-digit rounding", canonical)
    return IndependentVerdict(CONTRADICTED, f"{source}: answer differs", canonical)


# -- per-capability checks ---------------------------------------------------


def expression_from_query(query: str) -> Optional[str]:
    """The arithmetic expression a query asks for, or ``None``."""
    text = (query or "").strip().lower()
    for phrase in _LEAD_PHRASES:
        if text.startswith(phrase):
            text = text[len(phrase):]
            break
    text = text.strip().rstrip("?=").strip()
    text = text.replace("^", "**").replace("×", "*").replace("÷", "/")
    if not text or not _ALLOWED_CHARS.match(text):
        return None
    if not re.search(r"\d", text):
        return None
    return text


def check_math_query(query: str, value: Any) -> IndependentVerdict:
    expression = expression_from_query(query)
    if expression is None:
        return IndependentVerdict(UNSUPPORTED, "query is not bounded arithmetic")
    try:
        expected = evaluate_arithmetic(expression)
    except ValueError as exc:
        message = str(exc)
        if message.startswith("undefined"):
            return IndependentVerdict(CONTRADICTED, f"query value is {message}")
        return IndependentVerdict(UNSUPPORTED, message)
    return _compare(expected, value, "query arithmetic")


def check_symbolic_model(model: Optional[Dict[str, Any]], value: Any) -> IndependentVerdict:
    if not isinstance(model, dict):
        return IndependentVerdict(UNSUPPORTED, "model definition not available")
    formulas = model.get("formulas")
    if not isinstance(formulas, list) or len(formulas) != 1:
        return IndependentVerdict(UNSUPPORTED, "model is not one closed formula")
    if model.get("variables"):
        return IndependentVerdict(UNSUPPORTED, "model has input variables")
    formula = formulas[0].get("formula") if isinstance(formulas[0], dict) else None
    if not isinstance(formula, str):
        return IndependentVerdict(UNSUPPORTED, "formula text not available")
    try:
        expected = evaluate_arithmetic(formula)
    except ValueError as exc:
        return IndependentVerdict(UNSUPPORTED, str(exc))
    return _compare(expected, value, "model formula")


def check_solver_result(
    capability_id: str,
    query: str,
    result: Dict[str, Any],
    model_lookup: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
) -> IndependentVerdict:
    """Independent verdict for one solver result.

    ``result`` is used only for the answer being checked (``value``); the
    expected value always comes from ``query`` or ``model_lookup``.
    """
    value = result.get("value") if isinstance(result, dict) else None
    if value is None:
        return IndependentVerdict(UNSUPPORTED, "no value to check")
    if capability_id == "solve.math":
        return check_math_query(query, value)
    if capability_id == "solve.symbolic":
        model = None
        if model_lookup is not None:
            try:
                model = model_lookup(query)
            except Exception:  # a lookup failure leaves the answer unverified
                model = None
        return check_symbolic_model(model, value)
    return IndependentVerdict(UNSUPPORTED, "no independent check for this capability")
