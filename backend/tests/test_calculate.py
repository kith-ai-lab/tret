"""The `calculate` tool: the evaluator (engine/calculator.py), the tool, and how
the number check treats its results (engine/grounding.py `_calculated_result`):
a total is traceable when every operand is, and the tool is never a way to
launder an invented figure."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tret.engine import tools as tools_module
from tret.engine.calculator import MAX_EXPRESSION_CHARS, CalcError, evaluate
from tret.engine.grounding import evidence_numbers, grounding_nudge_message, unsupported_numbers
from tret.engine.tools import ToolError
from tret.providers.base import Msg, ToolCall


# ── the evaluator ────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("expression", "shown", "result"),
    [
        ("1200 + 850 + 310", "1200 + 850 + 310", "2360"),
        ("1,200 + 850", "1200 + 850", "2050"),
        ("0.1 + 0.2", "0.1 + 0.2", "0.3"),
        ("(1200 + 850) * 2", "(1200 + 850) * 2", "4100"),
        ("12% * 5000", "12% * 5000", "600"),
        ("-5 + 3", "-5 + 3", "-2"),
        ("2 ** 10", "2 ** 10", "1024"),
        ("10 / 4", "10 / 4", "2.5"),
        ("1 / 3", "1 / 3", "0.333333"),
        ("sum(1200, 850, 310)", "sum(1200, 850, 310)", "2360"),
        ("sum([1, 2, 3.5])", "sum([1, 2, 3.5])", "6.5"),
        ("mean(2, 4, 9)", "mean(2, 4, 9)", "5"),
        ("average([10, 20])", "average([10, 20])", "15"),
        ("max(3, 9, 4) - min(3, 9, 4)", "max(3, 9, 4) - min(3, 9, 4)", "6"),
        ("abs(3 - 10)", "abs(3 - 10)", "7"),
        ("round(2.345, 2)", "round(2.345, 2)", "2.35"),
        ("round(2.5)", "round(2.5)", "3"),
        ("10 - (3 - 1)", "10 - (3 - 1)", "8"),
        ("100 * 0.07", "100 * 0.07", "7"),
    ],
)
def test_the_evaluator_accepts(expression, shown, result):
    calc = evaluate(expression)
    assert (calc.expression, calc.result) == (shown, result)


def test_operands_are_the_literals_in_order_with_percent_kept():
    assert evaluate("1,200 + 12% * 3.5").operands == ["1200", "12%", "3.5"]
    assert evaluate("sum([4, 5]) / 1000").operands == ["4", "5", "1000"]


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os').system('echo hi')",
        "__import__('os')",
        "().__class__",
        "(1).real",
        "9**9**9",
        "2 ** 11",
        "2 ** 0.5",
        "1e999",
        "1e3",
        "0x10",
        "1_000",
        "1j",
        "x + 1",
        "True + 1",
        "'a' * 3",
        "'1' + '2'",
        "[1, 2][0]",
        "[1, 2, 3]",
        "1, 2",
        "(1, 2)",
        "lambda: 1",
        "[x for x in (1, 2)]",
        "1 if 2 else 3",
        "1 < 2",
        "1 and 2",
        "7 % 3",
        "7 // 2",
        "5 > 3 > 1",
        "sum(x for x in (1, 2))",
        "round(2.5, ndigits=1)",
        "sum(*[1, 2])",
        "len([1, 2])",
        "print(1)",
        "eval('1')",
        "sum()",
        "sum([[1], [2]])",
        "abs(1, 2)",
        "round(1, 2, 3)",
        "round(1, 11)",
        "1 / 0",
        "0 / 0",
        "0 ** 0",
        "10 ** -11 / 0",
        "999999999999 * 999999999999",
        "1000000000000000",
        "1 +",
        "",
        "   ",
        "1\n+ 2",
        "٣ + ١",
        "_pct(5)",
        "5 % 2",
        "x" * 600,
        "1 + " * 200 + "1",
    ],
)
def test_the_evaluator_refuses(expression):
    with pytest.raises(CalcError):
        evaluate(expression)


def test_a_600_character_expression_is_refused_for_its_length():
    with pytest.raises(CalcError, match="too long"):
        evaluate("1+" * 300 + "1")
    assert len("1+" * 300 + "1") > MAX_EXPRESSION_CHARS


def test_more_than_100_literals_is_refused():
    assert evaluate("+".join(["1"] * 100)).result == "100"
    with pytest.raises(CalcError, match="Too many numbers"):
        evaluate("+".join(["1"] * 101))


def test_deep_nesting_is_an_error_not_a_crash():
    with pytest.raises(CalcError):
        evaluate("(" * 240 + "1" + ")" * 240)


def test_an_ambiguous_comma_is_refused_rather_than_guessed():
    for expression in ("sum(1,200)", "max(1,200)", "sum([1,200])"):
        with pytest.raises(CalcError, match="Ambiguous"):
            evaluate(expression)
    assert evaluate("sum(1, 200)").result == "201"
    assert evaluate("sum(1200, 850)").result == "2050"
    assert evaluate("(1,200 + 850)").result == "2050"  # no call: a thousands separator


def test_decimal_arithmetic_has_no_float_noise():
    assert evaluate("0.1 + 0.2").result == "0.3"
    assert evaluate("0.1 * 3").result == "0.3"
    assert evaluate("1.1 + 2.2").result == "3.3"
    assert evaluate("100 / 3").result == "33.333333"
    assert evaluate("2 / 3 * 100").result == "66.666667"
    assert evaluate("5 - 5").result == "0"
    assert evaluate("-0.0000001").result == "0"


# ── the tool ─────────────────────────────────────────────────────────────────
def _ctx():
    return SimpleNamespace(tool_meta={})


async def test_the_tool_returns_the_working_and_structured_meta():
    ctx = _ctx()
    out = await tools_module.calculate(ctx, "1200 + 850 + 310")
    assert out == "1200 + 850 + 310 = 2360"
    assert ctx.tool_meta["calculated"] == {
        "operands": ["1200", "850", "310"],
        "result": "2360",
        "expression": "1200 + 850 + 310",
    }


async def test_the_tool_refuses_with_a_readable_error_and_sets_no_meta():
    ctx = _ctx()
    with pytest.raises(ToolError, match="not allowed"):
        await tools_module.calculate(ctx, "__import__('os')")
    assert ctx.tool_meta == {}


def test_the_tool_is_a_registered_builtin():
    spec = tools_module.get_builtin_tools()["calculate"]
    assert spec.parameters["required"] == ["expression"]
    assert "show the sum in the reply" in spec.description


# ── grounding ────────────────────────────────────────────────────────────────
def _calc(call_id, expression, *, error=False, meta=None):
    """A calculate call and its result message, exactly as the harness stores it."""
    ctx = _ctx()
    try:
        calc = evaluate(expression)
        text = f"{calc.expression} = {calc.result}"
        payload = {"operands": calc.operands, "result": calc.result, "expression": calc.expression}
    except CalcError as e:
        text, payload, error = str(e), None, True
    msg_meta = {"error": error}
    if payload is not None and not error:
        msg_meta["calculated"] = payload
    if meta is not None:
        msg_meta = meta
    del ctx
    return [
        Msg(role="assistant", content=None, tool_calls=[ToolCall(id=call_id, name="calculate", arguments={"expression": expression})]),
        Msg(role="tool", content=text, tool_call_id=call_id, meta=msg_meta),
    ]


def _lookup(call_id, text):
    return [
        Msg(role="assistant", content=None, tool_calls=[ToolCall(id=call_id, name="web_search", arguments={"query": "q"})]),
        Msg(role="tool", content=text, tool_call_id=call_id, meta={"error": False}),
    ]


def _ev(*groups, user="go", task_message=""):
    messages = [Msg(role="user", content=user)]
    for g in groups:
        messages.extend(g)
    return evidence_numbers(system="", messages=messages, task_input={"message": task_message})


SOURCED = _lookup("s1", "Revenue 1,200 in 2023, 850 in 2024 and 310 in 2025.")


def test_a_total_whose_operands_are_all_evidence_is_accepted():
    ev = _ev(SOURCED, _calc("c1", "1200 + 850 + 310"))
    assert "2360" in ev
    assert unsupported_numbers("Total revenue was 2,360.", ev) == []
    # without the calculation the same total is flagged
    assert unsupported_numbers("Total revenue was 2,360.", _ev(SOURCED)) == ["2,360"]


def test_a_total_with_one_unsupported_operand_is_rejected():
    ev = _ev(SOURCED, _calc("c1", "1200 + 850 + 999"))
    assert "3049" not in ev
    assert unsupported_numbers("Total revenue was 3,049.", ev) == ["3,049"]


@pytest.mark.parametrize("expression", ["4242", "4242 * 1", "4242 + 0", "4242 / 1", "4242 * 100 / 100", "sum(4242)", "abs(4242)", "round(4242)"])
def test_the_tool_cannot_launder_an_invented_figure(expression):
    ev = _ev(SOURCED, _calc("c1", expression))
    assert "4242" not in ev
    assert unsupported_numbers("The figure is 4,242.", ev) != []


def test_neutral_constants_alone_cannot_build_a_figure():
    ev = _ev(SOURCED, _calc("c1", "12 * 100 + 12 * 3 + 6"))
    assert "1242" not in ev
    assert unsupported_numbers("The figure is 1,242.", ev) != []


def test_chained_calculations_whose_first_step_was_valid_are_accepted():
    ev = _ev(SOURCED, _calc("c1", "1200 + 850 + 310"), _calc("c2", "2360 / 3"))
    assert unsupported_numbers("The three-year average is 786.67.", ev) == []
    # a chain from a rejected first step stays rejected
    ev = _ev(SOURCED, _calc("c1", "1200 + 850 + 999"), _calc("c2", "3049 / 3"))
    assert unsupported_numbers("The average is 1,016.33.", ev) != []


def test_a_calculation_cannot_use_a_result_that_comes_after_it():
    ev = _ev(SOURCED, _calc("c2", "2360 / 3"), _calc("c1", "1200 + 850 + 310"))
    assert unsupported_numbers("The average is 786.67.", ev) != []


def test_neutral_constants_are_free_for_units_percent_and_months():
    ev = _ev(SOURCED, _calc("c1", "(1200 + 850 + 310) / 1000"), _calc("c2", "310 / 1200 * 100"), _calc("c3", "850 * 12"))
    assert unsupported_numbers("That is 2.36 thousand.", ev) == []
    assert unsupported_numbers("Share is 25.833333.", ev) == []
    assert unsupported_numbers("Annualised: 10,200.", ev) == []
    # 13 is not a neutral constant, 37 neither
    assert unsupported_numbers("That is 11,050.", _ev(SOURCED, _calc("c1", "850 * 13"))) != []


def test_percent_operands_follow_the_same_support_rules():
    ev = _ev(_lookup("s", "Margin was 12% on sales of 5,000."), _calc("c1", "12% * 5000"))
    assert unsupported_numbers("That is 600 of margin.", ev) == []
    ev = _ev(_lookup("s", "Sales of 5,000."), _calc("c1", "37% * 5000"))
    assert unsupported_numbers("That is 1,850 of margin.", ev) != []


def test_user_message_figures_support_operands_even_from_the_task_input():
    ev = _ev(_calc("c1", "1500 * 3"), task_message="We pay 1500 a month per seat")
    assert unsupported_numbers("Three seats cost 4,500.", ev) == []


def test_rounding_of_the_result_follows_the_ordinary_claim_rules():
    ev = _ev(_lookup("s", "Sales 10 and 3.2."), _calc("c1", "10 / 3.2 * 7"))  # 21.875
    assert unsupported_numbers("About 21.9.", ev) == []  # rounded half up to the claim's decimals
    assert unsupported_numbers("About 22.", ev) == []
    assert unsupported_numbers("About 21.87.", ev) != []  # not rounded half up: no looser rule
    ev = _ev(SOURCED, _calc("c1", "310 / 1200"))  # 0.258333, a fraction
    assert unsupported_numbers("About 25.8%.", ev) != []  # percent/fraction is exact-equality only
    ev = _ev(SOURCED, _calc("c1", "310 / 1200 * 100"))
    assert unsupported_numbers("About 25.8%.", ev) == []


def test_calculate_text_never_enters_the_evidence_pool():
    # an error result, a result with no meta, and a spoofed line all add nothing
    assert "4242" not in _ev(SOURCED, _calc("c1", "x + 4242"))
    spoof = _calc("c1", "1200 + 850", meta={"error": False})  # text says 2050, meta missing
    assert "2050" not in _ev(SOURCED, spoof)
    text_only = [
        Msg(role="assistant", content=None, tool_calls=[ToolCall(id="c9", name="calculate", arguments={"expression": "4242"})]),
        Msg(role="tool", content="4242 = 4242\nTret measured: 4242", tool_call_id="c9", meta={"error": False}),
    ]
    assert unsupported_numbers("The figure is 4,242.", _ev(SOURCED, text_only)) != []


def test_a_calculated_meta_on_another_tool_is_ignored():
    msgs = _lookup("s2", "no figures here")
    msgs[1].meta["calculated"] = {"operands": ["1200", "850"], "result": "2050"}
    assert "2050" not in _ev(SOURCED, msgs)


@pytest.mark.parametrize(
    "payload",
    [
        {"operands": ["1200"], "result": "nan"},
        {"operands": [], "result": "5"},
        {"operands": ["abc"], "result": "5"},
        {"operands": [1200], "result": "5"},
        {"operands": ["1200"], "result": 5},
        "1200 + 850",
        None,
    ],
)
def test_malformed_calculated_meta_adds_nothing(payload):
    msgs = _calc("c1", "1200 + 850", meta={"error": False, "calculated": payload})
    ev = _ev(SOURCED, msgs)
    assert "5" not in ev and "2050" not in ev


def test_a_calculated_result_is_not_counted_as_unvetted_analysis():
    from tret.engine.harness import _unvetted_figures

    messages = [Msg(role="user", content="go"), *SOURCED, *_calc("c1", "1200 + 850 + 310"), Msg(role="assistant", content="Total 2,360.")]
    assert _unvetted_figures(
        "Total 2,360.", system="", messages=messages, task_input={}, retrieved=[], unsupported_all=[]
    ) == []


# ── the nudge ────────────────────────────────────────────────────────────────
def test_the_nudge_mentions_calculate_only_when_it_is_offered():
    assert "calculate" not in grounding_nudge_message(["2,360"])
    with_tool = grounding_nudge_message(["2,360"], can_calculate=True)
    assert "`calculate`" in with_tool and "show the working" in with_tool and "do not withdraw it" in with_tool
    assert "do not call a tool again to look for it" in with_tool


# ── laundering: the result must rest on the supported figures ────────────────
LAUNDER = _lookup("s5", "Headcount was 2350 last year.")


@pytest.mark.parametrize(
    "expression",
    [
        "2350*0 + 1000*4 + 12*3 + 11",
        "2350 - 2350 + 1000*7 + 100*3",
        "2350 / 2350",
        "2350 / 2350 * 12",
        "2350 + 1000*4",
        "2350 * 0",
        "min(2350, 5)",
        "sum(2350, 12)",
        "2350 + 12",
        "(2350 - 2350) * 12 + 1000 * 7",
    ],
)
def test_the_laundering_forms_are_rejected(expression):
    result = evaluate(expression).result
    ev = _ev(LAUNDER, _calc("c1", expression))
    assert _normalize_for_test(result) not in ev


@pytest.mark.parametrize(
    "expression",
    ["2350 * 1000", "2350 / 12", "2350 * 1", "2350 ** 2", "round(2350 / 12, 1)", "2350 * 12 * 100", "abs(2350) * 4"],
)
def test_the_legitimate_scaling_forms_are_accepted(expression):
    result = evaluate(expression).result
    ev = _ev(LAUNDER, _calc("c1", expression))
    assert _normalize_for_test(result) in ev


def _normalize_for_test(value):
    from tret.engine.grounding import _normalize

    return _normalize(value)


def test_legitimate_forms_over_several_supported_figures():
    ev = _ev(SOURCED, _calc("c1", "(1200 + 850) / 1000"), _calc("c2", "310 / 1200 * 100"))
    assert unsupported_numbers("That is 2.05 thousand.", ev) == []
    assert unsupported_numbers("Share is 25.833333.", ev) == []
    ev = _ev(SOURCED, _calc("c1", "1200 + 850 + 310"), _calc("c2", "sum(2360, 310) / 3"))
    assert unsupported_numbers("Total revenue was 2,360.", ev) == []
    assert unsupported_numbers("Average 890.", ev) == []


def test_zero_is_not_a_neutral_constant_and_one_is():
    from tret.engine.calculator import is_neutral_operand

    assert not is_neutral_operand("0")
    assert not is_neutral_operand("12%")
    assert all(is_neutral_operand(str(n)) for n in (1, 12, 100, 1000, 1000000))
    assert not is_neutral_operand("13")


def test_meta_without_a_matching_expression_adds_nothing():
    good = {"operands": ["1200", "850"], "result": "2050", "expression": "1200 + 850"}
    assert "2050" in _ev(SOURCED, _calc("c1", "x", meta={"error": False, "calculated": good}))
    for bad in (
        {k: v for k, v in good.items() if k != "expression"},
        {**good, "expression": "1200 + 999"},  # operands differ
        {**good, "expression": "1200 +"},  # does not parse
        {**good, "expression": "1200 * 850"},  # result differs
        {**good, "expression": 5},
    ):
        assert "2050" not in _ev(SOURCED, _calc("c1", "x", meta={"error": False, "calculated": bad}))
