"""The arithmetic behind the `calculate` tool (`engine/tools.py`).

Pure and side-effect free: the expression is parsed with `ast` and walked here,
node by node. Nothing is ever `eval`ed, and only the node types below are
understood; everything else (names, attributes, subscripts, strings, lambdas,
comprehensions, comparisons, keyword arguments, other calls) is refused with a
`CalcError` the model can read.

Arithmetic is `decimal.Decimal`, so 0.1 + 0.2 is 0.3. Numbers may carry thousands
separators ("1,200") and a trailing percent sign ("12%" is 0.12); anything
ambiguous is refused rather than guessed (see `_normalise_numbers`).

`evaluate` returns the normalised expression, the formatted result, and the
numeric literals the expression used, in order (`operands`, a percent kept as
"12%"). The number check (`engine/grounding.py`, `_calculated_result`) reads those
operands, never the text, to decide whether the result may count as evidence.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from decimal import (
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)

MAX_EXPRESSION_CHARS = 500
MAX_LITERALS = 100
MAX_MAGNITUDE = Decimal(10) ** 15  # literals, intermediate values and the result
MAX_EXPONENT = 10
RESULT_PLACES = 6  # the result is rounded (half up) to at most this many decimals

_FUNCTIONS = frozenset({"sum", "min", "max", "abs", "round", "mean", "average"})
_PERCENT = "_pct"  # internal: "12%" becomes `_pct(12)`; never accepted from the model

_LITERAL_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?|\.[0-9]+")
_THOUSANDS_RE = re.compile(r"(?<![0-9.,])[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?(?![0-9,])")
_PERCENT_RE = re.compile(r"((?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+))%")
_CALL_OR_LIST_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\s*\(|\[")

_CONTEXT = Context(prec=40, traps=[InvalidOperation, DivisionByZero, Overflow])


class CalcError(ValueError):
    """A reason the expression was refused, written for the model to read."""


@dataclass(frozen=True)
class Calculation:
    expression: str  # normalised, as shown in the result
    result: str  # formatted, no spurious trailing digits
    operands: list[str]  # numeric literals in order; a percent keeps its "%"


def format_decimal(value: Decimal) -> str:
    """Fixed notation, rounded half up to `RESULT_PLACES` decimals, trailing zeros
    and a "-0" dropped: 2360, 0.3, 0.333333."""
    quant = Decimal(1).scaleb(-RESULT_PLACES)
    value = value.quantize(quant, rounding=ROUND_HALF_UP) if value.as_tuple().exponent < -RESULT_PLACES else value
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _normalise_numbers(expression: str) -> str:
    """Thousands separators out ("1,200" -> "1200"), percents into the internal
    `_pct(...)` form. A thousands-looking "1,200" is refused where a comma could
    equally separate arguments (any call or list in the expression), because
    `sum(1,200)` is either 1200 or 201 and a guess would be a wrong total."""
    if _PERCENT in expression:
        raise CalcError("Names are not allowed; use only numbers, + - * / **, parentheses and the listed functions")
    if _THOUSANDS_RE.search(expression) and _CALL_OR_LIST_RE.search(expression):
        raise CalcError(
            "Ambiguous comma: write numbers without thousands separators (1200, not 1,200) "
            "when calling a function, and put a space after each comma between arguments"
        )
    expression = _THOUSANDS_RE.sub(lambda m: m.group().replace(",", ""), expression)
    return _PERCENT_RE.sub(lambda m: f"{_PERCENT}({m.group(1)})", expression)


class _Walker:
    def __init__(self, source: str, perturb: str | None = None) -> None:
        self.source = source
        self.operands: list[str] = []
        # Sensitivity probe (`result_depends_on_operands`): every occurrence of the
        # operand written exactly like this is scaled by 1.01 (or +1 when it is 0).
        self.perturb = perturb

    def literal(self, node: ast.expr, *, percent: bool = False) -> tuple[Decimal, str]:
        if not isinstance(node, ast.Constant) or isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise CalcError("Only plain numbers are allowed here")
        text = ast.get_source_segment(self.source, node) or ""
        if not _LITERAL_RE.fullmatch(text):
            raise CalcError(f"Write numbers in plain decimal form; {text[:20]!r} is not accepted")
        if len(self.operands) >= MAX_LITERALS:
            raise CalcError(f"Too many numbers (the limit is {MAX_LITERALS})")
        value = Decimal(text)
        if value >= MAX_MAGNITUDE:
            raise CalcError("A number in the expression is too large")
        raw = f"{text}%" if percent else text
        self.operands.append(raw)
        if percent:
            value = value / 100
        if self.perturb is not None and raw == self.perturb:
            value = value * Decimal("1.01") if value != 0 else value + 1
        return value, raw

    def check(self, value: Decimal) -> Decimal:
        if not value.is_finite() or abs(value) >= MAX_MAGNITUDE:
            raise CalcError("The result is too large")
        return value

    def walk(self, node: ast.AST) -> tuple[Decimal, str]:
        if isinstance(node, ast.Constant):
            return self.literal(node)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value, text = self.walk(node.operand)
            if isinstance(node.operand, ast.BinOp):
                text = f"({text})"
            return (value if isinstance(node.op, ast.UAdd) else -value), ("+" if isinstance(node.op, ast.UAdd) else "-") + text
        if isinstance(node, ast.BinOp):
            return self.binop(node)
        if isinstance(node, ast.Call):
            return self.call(node)
        raise CalcError(f"{type(node).__name__} is not allowed; use only numbers, + - * / **, parentheses and {', '.join(sorted(_FUNCTIONS))}")

    def binop(self, node: ast.BinOp) -> tuple[Decimal, str]:
        op = node.op
        left, ltext = self.walk(node.left)
        if isinstance(op, ast.Pow):
            right, rtext = self.walk(node.right)
            if right != right.to_integral_value() or abs(right) > MAX_EXPONENT:
                raise CalcError(f"An exponent must be a whole number from -{MAX_EXPONENT} to {MAX_EXPONENT}")
        else:
            right, rtext = self.walk(node.right)
        symbol = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Pow: "**"}.get(type(op))
        if symbol is None:
            raise CalcError(f"The operator {type(op).__name__} is not allowed; use + - * / and **")
        try:
            if isinstance(op, ast.Add):
                value = left + right
            elif isinstance(op, ast.Sub):
                value = left - right
            elif isinstance(op, ast.Mult):
                value = left * right
            elif isinstance(op, ast.Div):
                value = left / right
            else:
                value = left**right
        except DivisionByZero:
            raise CalcError("Division by zero") from None
        except InvalidOperation:
            raise CalcError("That operation is undefined (for example 0/0 or 0**0)") from None
        except Overflow:
            raise CalcError("The result is too large") from None
        # Parenthesise a child only where precedence needs it.
        prec = {"+": 1, "-": 1, "*": 2, "/": 2, "**": 4}

        def wrap(child: ast.expr, text: str, *, right_side: bool) -> str:
            if isinstance(child, ast.BinOp):
                cs = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Pow: "**"}[type(child.op)]
                if prec[cs] < prec[symbol] or (right_side and prec[cs] == prec[symbol] and symbol in ("-", "/")) or symbol == "**":
                    return f"({text})"
            elif isinstance(child, ast.UnaryOp) and symbol == "**":
                return f"({text})"
            return text

        return self.check(value), f"{wrap(node.left, ltext, right_side=False)} {symbol} {wrap(node.right, rtext, right_side=True)}"

    def numbers(self, args: list[ast.expr]) -> tuple[list[Decimal], str]:
        """The numeric arguments of a call: each argument, or the elements of a
        single list or tuple. Nested lists and starred arguments are refused."""
        if len(args) == 1 and isinstance(args[0], (ast.List, ast.Tuple)):
            items = args[0].elts
            open_, close = ("[", "]") if isinstance(args[0], ast.List) else ("(", ")")
            wrapped = True
        else:
            items, open_, close, wrapped = args, "", "", False
        values: list[Decimal] = []
        texts: list[str] = []
        for item in items:
            if isinstance(item, (ast.List, ast.Tuple, ast.Starred)):
                raise CalcError("Pass numbers, or a single list of numbers")
            value, text = self.walk(item)
            values.append(value)
            texts.append(text)
        joined = ", ".join(texts)
        return values, (f"{open_}{joined}{close}" if wrapped else joined)

    def call(self, node: ast.Call) -> tuple[Decimal, str]:
        if not isinstance(node.func, ast.Name) or node.keywords:
            raise CalcError("Only these functions are allowed, with plain arguments: " + ", ".join(sorted(_FUNCTIONS)))
        name = node.func.id
        if name == _PERCENT:
            return self.literal(node.args[0], percent=True)
        if name not in _FUNCTIONS:
            raise CalcError(f"The function {name!r} is not allowed; use " + ", ".join(sorted(_FUNCTIONS)))
        if name == "round":
            return self.round_call(node)
        values, text = self.numbers(node.args)
        if not values:
            raise CalcError(f"{name} needs at least one number")
        if name == "abs":
            if len(node.args) != 1 or len(values) != 1 or isinstance(node.args[0], (ast.List, ast.Tuple)):
                raise CalcError("abs takes exactly one number")
            result = abs(values[0])
        elif name == "sum":
            result = sum(values, Decimal(0))
        elif name == "min":
            result = min(values)
        elif name == "max":
            result = max(values)
        else:  # mean / average
            result = sum(values, Decimal(0)) / len(values)
        return self.check(result), f"{name}({text})"

    def round_call(self, node: ast.Call) -> tuple[Decimal, str]:
        if not 1 <= len(node.args) <= 2 or any(isinstance(a, (ast.List, ast.Tuple, ast.Starred)) for a in node.args):
            raise CalcError("round takes a number and, optionally, a number of decimal places")
        value, text = self.walk(node.args[0])
        places = 0
        if len(node.args) == 2:
            digits, dtext = self.walk(node.args[1])
            if digits != digits.to_integral_value() or not 0 <= digits <= 10:
                raise CalcError("round's decimal places must be a whole number from 0 to 10")
            places = int(digits)
            text = f"{text}, {dtext}"
        return self.check(value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)), f"round({text})"


def _run(expression: str, perturb: str | None = None) -> tuple[Decimal, str, list[str], ast.expr]:
    """Parse and walk `expression`: (value before rounding, normalised text, operands, tree)."""
    if not isinstance(expression, str) or not expression.strip():
        raise CalcError("Pass an arithmetic expression, for example 1200 + 850 + 310")
    if len(expression) > MAX_EXPRESSION_CHARS:
        raise CalcError(f"The expression is too long (the limit is {MAX_EXPRESSION_CHARS} characters)")
    if not expression.isascii() or any(c in expression for c in "\n\r\x00"):
        raise CalcError("Use a single line of plain ASCII characters")
    source = _normalise_numbers(expression.strip())
    try:
        tree = ast.parse(source, mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        raise CalcError("That is not a valid arithmetic expression") from None
    walker = _Walker(source, perturb)
    try:
        with localcontext(_CONTEXT):
            value, text = walker.walk(tree.body)
    except RecursionError:
        raise CalcError("The expression is nested too deeply") from None
    if not walker.operands:
        raise CalcError("The expression contains no numbers")
    return value, text, list(walker.operands), tree.body


def evaluate(expression: str) -> Calculation:
    """Evaluate `expression` or raise `CalcError`. See the module docstring."""
    value, text, operands, _tree = _run(expression)
    return Calculation(expression=text, result=format_decimal(value), operands=operands)


# ── what the number check asks about a calculation ───────────────────────────
# Constants a calculation may use without a source: a hundred (percentages), a
# thousand / a million (units), and the integers 1 to 12 (months, counts). They may
# only SCALE a supported figure, never be added to it or stand in for one.
NEUTRAL_CONSTANTS = frozenset({Decimal(100), Decimal(1000), Decimal(1_000_000), *map(Decimal, range(1, 13))})


def is_neutral_operand(raw: str) -> bool:
    """True for an operand written as a neutral constant (never a percent)."""
    if "%" in raw:
        return False
    try:
        return Decimal(raw) in NEUTRAL_CONSTANTS
    except InvalidOperation:
        return False


def _neutral_only(node: ast.AST) -> bool:
    """The subtree is built from neutral constants alone (no percent, no supported figure)."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float)) and not isinstance(node.value, bool) and Decimal(repr(node.value)) in NEUTRAL_CONSTANTS
    if isinstance(node, ast.UnaryOp):
        return _neutral_only(node.operand)
    if isinstance(node, ast.BinOp):
        return _neutral_only(node.left) and _neutral_only(node.right)
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == _PERCENT:
            return False
        return bool(node.args) and all(_neutral_only(a) for a in node.args)
    if isinstance(node, (ast.List, ast.Tuple)):
        return bool(node.elts) and all(_neutral_only(e) for e in node.elts)
    return False


def neutral_constants_only_scale(tree: ast.AST) -> bool:
    """False when any additive term (at any depth) or any argument of sum / min /
    max / mean / average is made only of neutral constants: `X + 1000 * 4`,
    `sum(X, 12)`. A round's digits count and an exponent are not additive terms."""
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
            if _neutral_only(node.left) or _neutral_only(node.right):
                return False
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"sum", "min", "max", "mean", "average"}:
            args = node.args
            if len(args) == 1 and isinstance(args[0], (ast.List, ast.Tuple)):
                args = args[0].elts
            if any(_neutral_only(a) for a in args):
                return False
    return True


def result_depends_on_operands(expression: str, operands: list[str], result: str) -> bool:
    """Whether the calculation recorded as (`expression`, `operands`, `result`) is
    one whose result really rests on its non-neutral figures.

    The expression (the normalised text the tool showed) is parsed again here; it
    must give back exactly those operands and that result. Neutral constants may
    only scale (`neutral_constants_only_scale`). And for every distinct non-neutral
    operand, scaling each of its occurrences by 1.01 (or adding 1 to a 0) must
    change the unrounded result: that rules out `X - X + ...`, `X / X`, `X * 0`
    and `min(X, 5)`, where the figure is a decoration on a number made up."""
    try:
        value, _text, ops, tree = _run(expression)
        if ops != operands or format_decimal(value) != result:
            return False
        if not neutral_constants_only_scale(tree):
            return False
        for raw in dict.fromkeys(o for o in ops if not is_neutral_operand(o)):
            moved, _t, _o, _tree = _run(expression, perturb=raw)
            if moved == value:
                return False
    except CalcError:
        return False
    return True
