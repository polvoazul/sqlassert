"""The Builtins a dialect's functions and operators lower to
(`dialect_builtins`): strictness, totality and injectivity."""

from __future__ import annotations

from functools import cache
from typing import assert_never

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.dialects import DialectSemantics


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
    remainder only where division by zero raises too (`checked_division`).
    A CAST from JSON is not total anywhere (`convert._is_json`): JSON `null`
    is a value that casts to NULL. `+`, `-` and negation are injective in every
    dialect: values are assumed to stay in range (ADR 0007). `||`, `concat()`, `concat_ws()`, `greatest()`, `least()` and
    subscripts (`xs[1]`) as each dialect treats NULL (MySQL's `||` is OR)."""
    checked = meaning.checked_arithmetic
    casts = meaning.casts_raise

    def builtin(name: str, arity: int, *, total: bool = True, injective: bool = False) -> ir.Builtin:
        return ir.Builtin(name=name, strict=(True,) * arity, total=(True,) * arity if total else None, injective=injective)

    binary = {
        exp.NEQ: "<>", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.Like: "LIKE", exp.ILike: "ILIKE",
        exp.BitwiseAnd: "&", exp.BitwiseOr: "|", exp.BitwiseXor: "^", exp.BitwiseLeftShift: "<<", exp.BitwiseRightShift: ">>",
    }
    division = {exp.Div: "/", exp.IntDiv: "//", exp.Mod: "%"}
    builtins: dict[type[Expr], tuple[ir.Builtin, tuple[str, ...]]] = {
        **{node: (builtin(name, 2, total=casts), ("this", "expression")) for node, name in binary.items()},
        exp.Mul: (builtin("*", 2, total=checked), ("this", "expression")),
        **{node: (builtin(name, 2, total=meaning.checked_division), ("this", "expression")) for node, name in division.items()},
        **{node: (builtin(name, 2, total=checked, injective=True), ("this", "expression")) for node, name in {exp.Add: "+", exp.Sub: "-"}.items()},
        exp.Neg: (builtin("unary -", 1, total=checked, injective=True), ("this",)),
        exp.Not: (builtin("NOT", 1, total=casts), ("this",)),
        exp.BitwiseNot: (builtin("~", 1, total=casts), ("this",)),
        exp.Cast: (builtin("CAST", 1, total=checked), ("this",)),
        # `1 BETWEEN NULL AND 0` is FALSE.
        exp.Between: (ir.Builtin(name="BETWEEN", strict=(True, False, False), total=(True, True, True) if casts else None, injective=False), ("this", "low", "high")),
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
        exp.Nullif: (ir.Builtin(name="nullif", strict=(True, False), total=None, injective=False), ("this", "expression")),
    }
    for node in meaning.hash_functions:
        builtins[getattr(exp, node)] = (builtin(_HASH_NAMES[node], 1), ("this",))
    match meaning.pipes:
        case "strict":
            builtins[exp.DPipe] = (builtin("||", 2), ("this", "expression"))
        case "lenient":
            builtins[exp.DPipe] = (ir.Builtin(name="||", strict=(False, False), total=(True, True), injective=False), ("this", "expression"))
        case None:
            pass
        case _:
            assert_never(meaning.pipes)
    match meaning.concat:
        case "strict":
            builtins[exp.Concat] = (
                ir.BuiltinVariadic(name="concat", strict=(), total=(), injective=False, repeated_strict=True, repeated_total=True), ("expressions",),
            )
        case "skips-null":
            # `concat(NULL)` is ''.
            builtins[exp.Concat] = (
                ir.BuiltinVariadic(name="concat", strict=(), total=(), injective=False, repeated_strict=False, repeated_total=False), ("expressions",),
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
                    ir.BuiltinVariadic(
                        name=name, strict=(False,), total=None, injective=False, repeated_strict=False, repeated_total=False, skips_null=True,
                    ),
                    ("this", "expressions"),
                )
        case "strict":
            # NULL when any argument is: `greatest(NULL, 1)` is NULL.
            for node, name in {exp.Greatest: "greatest", exp.Least: "least"}.items():
                builtins[node] = (
                    ir.BuiltinVariadic(name=name, strict=(True,), total=None, injective=False, repeated_strict=True, repeated_total=False),
                    ("this", "expressions"),
                )
        case None:
            pass
        case _:
            assert_never(meaning.greatest)
    if meaning.subscript_strict:
        # NULL for a NULL list, and for an index out of range or a NULL element.
        builtins[exp.Bracket] = (ir.Builtin(name="[]", strict=(True, False), total=None, injective=False), ("this", "expressions"))
    match meaning.concat_ws:
        case "strict":
            builtins[exp.ConcatWs] = (
                ir.BuiltinVariadic(name="concat_ws", strict=(True,), total=(True,), injective=False, repeated_strict=True, repeated_total=True),
                ("expressions",),
            )
        case "skips-null":
            # NULL values are skipped: `concat_ws(',', NULL)` is ''.
            builtins[exp.ConcatWs] = (
                ir.BuiltinVariadic(name="concat_ws", strict=(True,), total=(True,), injective=False, repeated_strict=False, repeated_total=False),
                ("expressions",),
            )
        case None:
            pass
        case _:
            assert_never(meaning.concat_ws)
    return builtins
