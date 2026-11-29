"""The Builtins a dialect's functions and operators lower to
(`dialect_builtins`), each with its property function (ADR 0011):
strictness, totality and which arguments it is one-to-one in."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal, InvalidOperation
from functools import cache
from typing import assert_never

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.dialects import DialectSemantics
from sqlassert.ir.convert.value_types import cast_table


# The function each hash node is, as `DialectSemantics.hash_functions` names it.
_HASH_NAMES = {
    "MD5": "md5", "SHA": "sha1", "SHA2": "sha256", "MD5Digest": "md5 digest", "SHA1Digest": "sha1 digest", "SHA2Digest": "sha256 digest",
}


@cache
def dialect_builtins(meaning: DialectSemantics) -> dict[type[Expr], tuple[ir.Builtin, tuple[str, ...]]]:
    """Each modelled Builtin, by the SQLGlot node it lowers from (exactly that
    type: TRY_CAST, a subclass of CAST, may be NULL for a value), with the
    argument keys its parameters come from, a list key in place of a variadic
    Builtin's repeated parameter, as a dialect's semantics define it
    (`dialects.py`; `scripts/certify_dialects.py` probes each Builtin fact).

    Comparisons, LIKE, NOT, BETWEEN and the bitwise operators are never NULL
    for non-null arguments where a failed implicit cast raises (`casts_raise`;
    in Hive `1 < 'x'` is NULL). Arithmetic and CAST only
    where they raise an error rather than return NULL (`checked_arithmetic`:
    SQLite turns a NaN into NULL, MySQL a bad date CAST), and division and
    remainder only where division by zero raises too (`checked_division`),
    or where arithmetic is checked and the divisor is a non-zero literal.
    A CAST from JSON is not total anywhere (`convert._is_json`): JSON `null`
    is a value that casts to NULL. A CAST is one-to-one where the dialect's
    cast table keeps different values different (`_cast`). `+`, `-` and negation are one-to-one in
    each operand over exact numbers, `*` in one operand when the other is a
    non-zero literal, in every dialect: values are assumed to stay in range
    (ADR 0007). `||`, `concat()`, `concat_ws()`, `greatest()`, `least()` and
    subscripts (`xs[1]`) as each dialect treats NULL (MySQL's `||` is OR)."""
    checked = meaning.checked_arithmetic
    casts = meaning.casts_raise

    def builtin(name: str, arity: int, *, total: bool = True) -> ir.Builtin:
        return ir.Builtin.constant(name, (True,) * arity, (True,) * arity if total else None)

    binary = {
        exp.NEQ: "<>", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.Like: "LIKE", exp.ILike: "ILIKE",
        exp.BitwiseAnd: "&", exp.BitwiseOr: "|", exp.BitwiseXor: "^", exp.BitwiseLeftShift: "<<", exp.BitwiseRightShift: ">>",
    }
    division = {exp.Div: "/", exp.IntDiv: "//", exp.Mod: "%"}
    builtins: dict[type[Expr], tuple[ir.Builtin, tuple[str, ...]]] = {
        **{node: (builtin(name, 2, total=casts), ("this", "expression")) for node, name in binary.items()},
        exp.Mul: (_product(checked), ("this", "expression")),
        **{node: (_division(name, meaning), ("this", "expression")) for node, name in division.items()},
        **{node: (_sum(name, 2, checked), ("this", "expression")) for node, name in {exp.Add: "+", exp.Sub: "-"}.items()},
        exp.Neg: (_sum("unary -", 1, checked), ("this",)),
        exp.Not: (builtin("NOT", 1, total=casts), ("this",)),
        exp.BitwiseNot: (builtin("~", 1, total=casts), ("this",)),
        exp.Cast: (_cast(meaning), ("this",)),
        # `1 BETWEEN NULL AND 0` is FALSE.
        exp.Between: (ir.Builtin.constant("BETWEEN", (True, False, False), (True, True, True) if casts else None), ("this", "low", "high")),
        # Text functions take any value as text, so no cast fails. `trim(' ')`
        # is '', which is NULL where '' is.
        exp.Lower: (builtin("lower", 1), ("this",)),
        exp.Upper: (builtin("upper", 1), ("this",)),
        exp.Length: (builtin("length", 1), ("this",)),
        exp.Trim: (builtin("trim", 1, total=not meaning.empty_string_is_null), ("this",)),
        # A number read from bad text is an error only where a bad CAST is
        # (SQLite's `floor('x')` is NULL though its comparisons raise).
        exp.Abs: (builtin("abs", 1, total=checked), ("this",)),
        exp.Floor: (builtin("floor", 1, total=checked), ("this",)),
        exp.Ceil: (builtin("ceil", 1, total=checked), ("this",)),
        # NULL when its arguments are equal; NULL only through the first otherwise.
        exp.Nullif: (ir.Builtin.constant("nullif", (True, False), None), ("this", "expression")),
    }
    for node in meaning.hash_functions:
        builtins[getattr(exp, node)] = (builtin(_HASH_NAMES[node], 1), ("this",))
    match meaning.pipes:
        case "strict":
            builtins[exp.DPipe] = (builtin("||", 2), ("this", "expression"))
        case "lenient":
            builtins[exp.DPipe] = (ir.Builtin.constant("||", (False, False), (True, True)), ("this", "expression"))
        case None:
            pass
        case _:
            assert_never(meaning.pipes)
    match meaning.concat:
        case "strict":
            builtins[exp.Concat] = (
                ir.Builtin.constant("concat", (), (), repeated=(True, True)), ("expressions",),
            )
        case "skips-null":
            # `concat(NULL)` is ''.
            builtins[exp.Concat] = (
                ir.Builtin.constant("concat", (), (), repeated=(False, False)), ("expressions",),
            )
        case None:
            pass
        case _:
            assert_never(meaning.concat)
    match meaning.greatest:
        case "skips-null":
            # NULL only when every argument is: `greatest(NULL, 1)` is 1.
            for node, name in {exp.Greatest: "greatest", exp.Least: "least"}.items():
                builtins[node] = (
                    ir.Builtin.constant(name, (False,), None, repeated=(False, False), skips_null=True),
                    ("this", "expressions"),
                )
        case "strict":
            # NULL when any argument is: `greatest(NULL, 1)` is NULL.
            for node, name in {exp.Greatest: "greatest", exp.Least: "least"}.items():
                builtins[node] = (
                    ir.Builtin.constant(name, (True,), None, repeated=(True, False)),
                    ("this", "expressions"),
                )
        case None:
            pass
        case _:
            assert_never(meaning.greatest)
    if meaning.subscript_strict:
        # NULL for a NULL list, and for an index out of range or a NULL element.
        builtins[exp.Bracket] = (ir.Builtin.constant("[]", (True, False), None), ("this", "expressions"))
    match meaning.concat_ws:
        case "strict":
            builtins[exp.ConcatWs] = (
                ir.Builtin.constant("concat_ws", (True,), (True,), repeated=(True, True)),
                ("expressions",),
            )
        case "skips-null":
            # NULL values are skipped: `concat_ws(',', NULL)` is ''.
            builtins[exp.ConcatWs] = (
                ir.Builtin.constant("concat_ws", (True,), (True,), repeated=(False, False)),
                ("expressions",),
            )
        case None:
            pass
        case _:
            assert_never(meaning.concat_ws)
    return builtins


def _exact(argument: ir.Argument) -> bool:
    return argument.typing is not None and argument.typing.exact_numeric


def _numeric(argument: ir.Argument) -> bool:
    """An exact number or a float: arithmetic over floats respects their
    equality, since the only distinct floats that compare equal, -0.0 and
    0.0, give results that compare equal under `+`, `-` and `*`."""
    return argument.typing is not None and (argument.typing.exact_numeric or argument.typing.floating)


def _non_zero(argument: ir.Argument) -> bool:
    """A numeric literal whose value is not zero."""
    literal = argument.literal
    if literal is None or literal.type != "numeric":
        return False
    try:
        return Decimal(literal.text) != 0
    except InvalidOperation:
        return False


def _sum(name: str, arity: int, checked: bool) -> ir.Builtin:
    """`+`, `-` or negation: strict, total where arithmetic is checked, and
    over exact numbers one-to-one in each operand, the others fixed (`a + 1`,
    `10 - a`, `-a`). A float rounds (1e16 + 1 = 1e16). It respects equality
    over any numbers (`_numeric`)."""
    strict = (True,) * arity

    def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
        exact = all(_exact(argument) for argument in arguments)
        if exact:
            reason = f"{name} of exact numbers is one-to-one in each operand"
        else:
            reason = f"{name} is one-to-one only over exact numbers: a float rounds (1e16 + 1 = 1e16)"
        numeric = all(_numeric(argument) for argument in arguments)
        return ir.CallProperties(
            strict=strict, total=strict if checked else None, respects=(numeric,) * arity, reflects=(exact,) * arity, reason=reason,
        )

    return ir.Builtin(name, arity, properties)


def _product(checked: bool) -> ir.Builtin:
    """`*`: strict, total where arithmetic is checked, and over exact numbers
    one-to-one in an operand when the other is a non-zero literal (`a * 2`;
    `a * 0` is 0 for every `a`)."""

    def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
        left, right = arguments
        exact = _exact(left) and _exact(right)
        reflects = (exact and _non_zero(right), exact and _non_zero(left))
        if not exact:
            reason = "* is one-to-one only over exact numbers: a float rounds"
        elif any(reflects):
            reason = "* of exact numbers by a non-zero literal is one-to-one in the other operand"
        else:
            reason = "* is one-to-one only by a non-zero literal: x * 0 is 0 for every x"
        numeric = _numeric(left) and _numeric(right)
        return ir.CallProperties(
            strict=(True, True), total=(True, True) if checked else None, respects=(numeric, numeric), reflects=reflects, reason=reason,
        )

    return ir.Builtin("*", 2, properties)


# Two values each division operator makes one, for its reason.
_MERGED_BY = {"/": "7 / 2 = 6 / 2 where it truncates integers", "//": "7 // 2 = 6 // 2", "%": "7 % 2 = 9 % 2"}


def _division(name: str, meaning: DialectSemantics) -> ir.Builtin:
    """`/`, integer division or `%`: strict, and total where division by zero
    raises (`checked_division`), or where arithmetic is checked
    (`checked_arithmetic`) and the divisor is a non-zero literal, which
    leaves no division by zero to give NULL. One-to-one in no operand; it
    respects equality only in an operand compared by identity (`1 / -0.0` is
    `-inf`, `1 / 0.0` is `inf`)."""

    def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
        total = meaning.checked_division or meaning.checked_arithmetic and _non_zero(arguments[1])
        return ir.CallProperties(
            strict=(True, True), total=(True, True) if total else None, respects=ir.identity_arguments(arguments),
            reflects=(False, False), reason=f"{name} is one-to-one in no operand ({_MERGED_BY[name]})",
        )

    return ir.Builtin(name, 2, properties)


def _cast(meaning: DialectSemantics) -> ir.Builtin:
    """CAST: strict, total where arithmetic is checked, and one-to-one in its
    operand where the dialect's cast table (`DialectSemantics.casts`) says the
    cast from the operand's type to the target keeps different values
    different (widening or injective), into a type compared by identity:
    `CAST(id AS TEXT)` of an integer, `CAST(d AS TIMESTAMP)` of a DATE. It
    respects equality where the operand compares by identity (equal values
    are identical), or the cast widens, keeping each value and so how it
    compares (a REAL into a DOUBLE: `-0.0 = 0.0` in both); not from a DOUBLE
    into text, where `-0.0 = 0.0` but '-0.0' <> '0.0'."""
    table = cast_table(meaning)
    checked = meaning.checked_arithmetic

    def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
        source = arguments[0].typing
        kind, why = table.classify(source, result)
        identity = result is not None and result.identity_comparison
        reflects = kind != "lossy" and identity
        if kind != "lossy" and not identity:
            why = f"{why}, but the target type does not compare by identity"
        respects = source is not None and (source.identity_comparison or kind == "widening")
        return ir.CallProperties(
            strict=(True,), total=(True,) if checked else None, respects=(respects,), reflects=(reflects,), reason=why,
        )

    return ir.Builtin("CAST", 1, properties)


def never_total(function: ir.Builtin) -> ir.Builtin:
    """`function`, but possibly NULL for non-null arguments: a CAST from JSON,
    whose `null` casts to NULL."""

    def properties(arguments: tuple[ir.Argument, ...], result: ir.ValueTyping | None) -> ir.CallProperties:
        return replace(function.properties(arguments, result), total=None)

    return replace(function, properties=properties)
