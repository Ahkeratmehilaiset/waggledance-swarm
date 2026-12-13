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
``+``/``-`` and parentheses are accepted, under fixed size bounds. Nothing
is passed to ``eval``, ``exec`` or ``compile`` for execution.
"""

from __future__ import annotations

import ast
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Callable, Dict, Optional

CONFIRMED = "confirmed"
CONTRADICTED = "contradicted"
UNSUPPORTED = "unsupported"

MAX_EXPRESSION_CHARS = 200
MAX_NODES = 64
MAX_EXPONENT = 64
MAX_RESULT_BITS = 400
# MathSolver prints non-integral results with six significant digits.
RELATIVE_TOLERANCE = Fraction(5, 1_000_000)

# Query words that only announce a calculation. Anything else alphabetic
# makes the query unsupported (functions, units, conversions, percent-of).
_LEAD_PHRASES = (
    "paljonko on", "kuinka paljon", "how much", "what is", "mikä on",
    "calculate", "paljonko", "compute", "montako", "laske", "eval",
)
_ALLOWED_CHARS = re.compile(r"^[0-9.+\-*/%() ]+$")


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


def _number(node: ast.Constant) -> Fraction:
    value = node.value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Unsupported("non-numeric literal")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _Unsupported("non-finite literal")
        return Fraction(Decimal(repr(value)))
    return Fraction(value)


def _check_size(value: Fraction) -> Fraction:
    if (value.numerator.bit_length() > MAX_RESULT_BITS
            or value.denominator.bit_length() > MAX_RESULT_BITS):
        raise _Unsupported("value outside bounds")
    return value


def _evaluate(node: ast.AST) -> Fraction:
    if isinstance(node, ast.Expression):
        return _evaluate(node.body)
    if isinstance(node, ast.Constant):
        return _check_size(_number(node))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        operand = _evaluate(node.operand)
        return operand if isinstance(node.op, ast.UAdd) else -operand
    if isinstance(node, ast.BinOp):
        left = _evaluate(node.left)
        right = _evaluate(node.right)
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
        return _evaluate(tree)
    except _Unsupported as exc:
        raise ValueError(f"unsupported: {exc}") from exc
    except _Undefined as exc:
        raise ValueError(f"undefined: {exc}") from exc


# -- answer comparison -----------------------------------------------------


def parse_answer(value: Any) -> Optional[Fraction]:
    """Exact numeric value of a solver answer, or ``None`` if not numeric."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Fraction(Decimal(repr(value)))
    if isinstance(value, str):
        text = value.strip()
        if not re.fullmatch(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?", text):
            return None
        try:
            return Fraction(Decimal(text))
        except (InvalidOperation, ValueError):
            return None
    return None


def _canonical(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{float(value):.6g}"


def answers_match(expected: Fraction, answer: Fraction) -> bool:
    """Exact for integral expectations, six significant digits otherwise."""
    if expected.denominator == 1:
        return answer == expected
    return abs(answer - expected) <= RELATIVE_TOLERANCE * abs(expected)


def _compare(expected: Fraction, value: Any, source: str) -> IndependentVerdict:
    answer = parse_answer(value)
    if answer is None:
        return IndependentVerdict(CONTRADICTED, f"{source}: answer is not a number",
                                  _canonical(expected))
    if answers_match(expected, answer):
        return IndependentVerdict(CONFIRMED, source, _canonical(expected))
    return IndependentVerdict(CONTRADICTED, f"{source}: answer differs",
                              _canonical(expected))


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
