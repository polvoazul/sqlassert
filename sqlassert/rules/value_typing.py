"""Value typing: how the values of a scalar expression compare, and the one
question every equality asks of it.

`scalar_typing(expression)` is the one place that decides what type an
expression has, or that it has none known: a column's, a literal's, a CAST's,
a function the dialect gives a fixed result type, integer arithmetic, a float
contaminating arithmetic, a CASE, COALESCE or NULLIF's results' common type.
Convert records only what SQL says of one node (a declared type, a literal's
kind, a CAST's target, a fixed result type); everything that follows from
those is derived here, so no two places can disagree about an expression.

Every equality asks one of two questions (ADR 0009):

- `exact_comparison(left, right)`: is `left = right` equal, so a TRUE
  comparison means both sides are the same value? Both types are known, and
  either both are text compared by identity, or both are of one type whose
  equal values are identical, or both are exact numbers (integers of any
  width, decimals of any scale, exact literals: the engine compares them by
  value), or one is a string literal and the other a date, time or timestamp
  compared by identity (the literal is read as that type). Equality Groups,
  value domains and foreign-key coverage carry facts from one side to the
  other, so they read this; so does the Hazard of a comparison that is not
  exact.
- `fixes(bound, value)`: once `value` is known, is at most one value of
  `bound` TRUE against it? An equal comparison fixes; so does one where the
  engine casts a side into the other's type keeping different values
  different (the dialect's cast table, `ir.CastTable.compared`: a DATE beside
  a TIMESTAMP is its midnight). Join keys, Functional Dependencies and
  pinning a column read this.

An unknown type gives no fact.

A Builtin's properties are a function of its arguments (ADR 0011):
`call_properties(call)` asks it with each argument's derived type, and
`reflected_operand(expression)` walks the calls that are one-to-one in their
one non-constant argument (`x + 1`, `-x`, `2 * x` over exact numbers), for
keys through a projection, an aggregate's picked value and join key binding.

Values are assumed to stay in range (ADR 0007): how a dialect overflows
changes no type here.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import assert_never

from sqlassert import ir
from sqlassert.python_engine import Result, Stratum, analysis, current_arena

# What `count(...)` is: an integer, not claimed to be a width.
_BIGINT = ir.ValueTyping("BIGINT", False, True, True, integer=4, family="integer")
# What exact arithmetic over a decimal is: no precision or scale is claimed, so no
# type but another computed decimal's is the same.
_DECIMAL_EXPRESSION = ir.ValueTyping("DECIMAL EXPRESSION", False, True, True, family="decimal")

_ARITHMETIC = {"+", "-", "*", "unary -"}


def _unknown(expression: object, why: str = "No type is known", premises: Sequence[Result] = ()) -> Result[ir.ValueTyping | None]:
    return Result(None, why, (expression,), list(premises))


def untyped_source(expression: ir.ScalarExpr) -> Result[ir.ValueTyping | None] | None:
    """Where `expression`'s unknown type comes from: the evidence of the
    deepest expression in it with no known type (`scalar_typing`, followed
    through each premise that is unknown too). None when its type is known."""
    result = scalar_typing(expression)
    if result.value is not None:
        return None
    while (unknown := next((premise for premise in result.premises if premise.value is None), None)) is not None:
        result = unknown
    return result


def _untyped_call(expression: ir.Call | ir.OpaquePureFunction | ir.OpaqueExpression) -> Result[ir.ValueTyping | None]:
    """A call with no known type: sqlassert knows no result type for it (the
    Diagnostic `unknown-function` says where), or does not model it."""
    if isinstance(expression, ir.OpaqueExpression):
        return _unknown(expression, "sqlassert does not model it, so its type is not known")
    return _unknown(expression, "sqlassert knows no result type for the function in this dialect")


@analysis(Stratum.COMPARISON)
def scalar_typing(expression: ir.ScalarExpr) -> Result[ir.ValueTyping | None]:
    """How the values of `expression` compare, or None when its type is not known."""
    expression = expression.closed
    match expression:
        case ir.ColumnRef(column=column):
            return _column_typing(column)
        case ir.Constant(typing=ir.ValueTyping() as typing) | ir.OpaqueExpression(typing=ir.ValueTyping() as typing):
            return Result(typing, "The type of a literal or a call the dialect types", (expression,))
        case ir.Count():
            return Result(_BIGINT, "count(...) is an integer", (expression,))
        case ir.AnyAggregate(input=value):
            # A picked value (min, max, any_value) is a value of its input.
            return scalar_typing(value)
        case ir.Call(typing=ir.ValueTyping() as typing) | ir.OpaquePureFunction(typing=ir.ValueTyping() as typing):
            return Result(typing, "The type of a CAST or of a function the dialect gives a fixed result type", (expression,))
        case ir.Call(typed_by=ir.ArgumentTyping() as by, arguments=arguments) | ir.OpaquePureFunction(typed_by=ir.ArgumentTyping() as by, arguments=arguments):
            return _argument_typing(expression, by, arguments[by.argument])
        case ir.Call(function=ir.Builtin(name="nullif"), arguments=arguments):
            return _common_typing(expression, arguments)
        case ir.Call(function=function) if function.name in _ARITHMETIC:
            return _arithmetic_typing(expression)
        case ir.Call():
            return _untyped_call(expression)
        case ir.OpaquePureFunction(arguments=arguments, results=tuple() as results):
            return _common_typing(expression, [arguments[position] for position in results])
        case ir.OpaquePureFunction() | ir.OpaqueExpression():
            return _untyped_call(expression)
        case ir.Constant():
            return _unknown(expression, "sqlassert claims no type for the literal in this dialect")
        case ir.NullLiteral():
            return _unknown(expression, "NULL has no type of its own")
        case ir.Coalesce(arguments=arguments):
            return _common_typing(expression, arguments)
        case ir.SimpleCase(thens=thens, default=default):
            return _common_typing(expression, [*thens, default])
        case (
            ir.Accumulation() | ir.Elements()
            | ir.Equality() | ir.NullSafeEquality() | ir.InList() | ir.IsNull() | ir.IsNotNull() | ir.And() | ir.Or()
        ):
            return _unknown(expression)
        case _:
            assert_never(expression)


def _argument_typing(expression: ir.ScalarExpr, by: ir.ArgumentTyping, argument: ir.ScalarExpr) -> Result[ir.ValueTyping | None]:
    """The type of a call that follows its argument's (`ir.ArgumentTyping`):
    the one the dialect gives for the argument's type, or the argument's own
    where it keeps it; unknown for any other type."""
    typed = scalar_typing(argument)
    if typed.value is None:
        return _unknown(expression, "The argument its type follows has no known type", [typed])
    result = dict(by.results).get(typed.value.comparison_type)
    if result is not None:
        return Result(result, "The type the dialect gives for its argument's type", (expression,), [typed])
    if by.keeps:
        return Result(typed.value, "The type of its argument", (expression,), [typed])
    return _unknown(expression, "The dialect gives no type for its argument's type")


@analysis(Stratum.COMPARISON)
def _column_typing(column: ir.OutputColumn) -> Result[ir.ValueTyping | None]:
    """The type of a column: the one it is declared with, else its expression's.
    A set operation's column has its inputs' when they share it, not the left
    input's: the engine would cast one to the other; a recursive CTE's has its
    base case's (the left input's) whatever the recursive arm computes, since
    the engine casts the arm to it or rejects a mismatch. A recursive reference's
    column has its base case's (`RecursiveRelation.typed_by`): the engine fixes
    the type there, and nothing else about its values is known."""
    relation = column.get_relation(current_arena().program)
    if isinstance(relation, ir.RecursiveRelation):
        base = relation.typed_by[relation.output_columns.index(column)] if relation.typed_by else None
        if base is None:
            return _unknown(column, "The base case of the recursion has no such column")
        typing = _column_typing(base)
        return Result(typing.value, "A recursive CTE's column has the type of its base case", (column,), [typing])
    if isinstance(relation, ir.SetOperation):
        if (arms := relation.arms(column)) is not None:
            if relation.recursive:
                base = _column_typing(arms[0])
                return Result(base.value, "A recursive CTE's column has the type of its base case, whatever the recursive arm computes", (column,), [base])
            left, right = (_column_typing(arm) for arm in arms)
            first, second = left.value, right.value
            if first is not None and second is not None and first.comparison_type == second.comparison_type:
                shared = replace(
                    first, binary_text=first.binary_text and second.binary_text,
                    identity_comparison=first.identity_comparison and second.identity_comparison,
                    exact_numeric=first.exact_numeric and second.exact_numeric, floating=first.floating and second.floating,
                    integer=first.integer if first.integer == second.integer else None, text=first.text and second.text,
                    temporal=first.temporal and second.temporal, family=first.family if first.family == second.family else None,
                    length=first.length if first.length == second.length else None,
                    precision=first.precision if first.precision == second.precision else None,
                    scale=first.scale if first.scale == second.scale else None,
                )
                return Result(shared, "Both inputs of the set operation share the type", (column,), [left, right])
            return _unknown(column, "The inputs of the set operation do not share a type", [left, right])
        return _unknown(column, "The inputs of the set operation do not share a type")
    if column.typing is not None:
        return Result(column.typing, "Declared type", (column,))
    return scalar_typing(column.scalar_expr)


def _common_typing(expression: ir.ScalarExpr, results: Sequence[ir.ScalarExpr]) -> Result[ir.ValueTyping | None]:
    """The type of an expression that returns one of `results` (or NULL): the
    one they share (the NULLs take it); among integer types the widest, an
    integer type being all that every engine promotes them to; a string
    literal beside text compared by identity, or beside a date, time or
    timestamp, is that type. None when a result has no known type, or the
    types differ (the Hazard `Mixed CASE types`)."""
    values = [result for result in results if not isinstance(result, ir.NullLiteral)]
    literals = [value for value in values if isinstance(value, ir.Constant) and value.value is not None and value.value.type == "string"]
    typed = [scalar_typing(value) for value in values if not any(value is literal for literal in literals)]
    typings = [result.value for result in typed]
    if None in typings:
        return _unknown(expression, "A result has no known type", typed)
    known = [typing for typing in typings if typing is not None]
    if not known:
        # Only NULLs and string literals: the literals' type.
        if not literals:
            return _unknown(expression, "Every result is NULL")
        first = scalar_typing(literals[0])
        return Result(first.value, "Every result is a string literal", (expression,), [first])
    premises = typed
    if literals:
        if not all(typing.binary_text or typing.temporal for typing in known):
            return _unknown(expression, "A string literal beside a type that is not text compared by identity, nor a date or time")
    if len(set(known)) == 1:
        return Result(known[0], "The results share a type", (expression,), premises)
    if (widest := _widest_integer(known)) is not None:
        return Result(widest, "The results are integers: the widest", (expression,), premises)
    return _unknown(expression, "The results have different types")


def _arithmetic_typing(call: ir.Call) -> Result[ir.ValueTyping | None]:
    """The type of `+`, `-`, `*` or negation over typed operands, in every
    dialect: values are assumed to stay in range (ADR 0007), so overflow does
    not change it.

    A float operand makes the result a float. Integers give the widest
    integer; the negation of an exact number has its type; any other
    arithmetic over exact numbers is a decimal, whose precision is not
    claimed. Any other call has no known type.

    Provenance: DuckDB 2.0.0 `typeof` (`-x` is `x`'s type; `x + 1`, `x * 2` of an
    integer type keep it; `DECIMAL(10,2) + 1` is `DECIMAL(13,2)`); other engines
    from memory (docs/dialects.md, "Types of computed expressions")."""
    operands = [scalar_typing(argument) for argument in call.arguments]
    typings = [operand.value for operand in operands]
    if any(typing is None for typing in typings):
        return _unknown(call, "An operand has no known type", operands)
    known = [typing for typing in typings if typing is not None]
    floats = [typing for typing in known if typing.floating]
    if floats:
        return Result(floats[0], "A float operand makes the arithmetic a float", (call,), operands)
    if (widest := _widest_integer(known)) is not None:
        return Result(widest, "Integer arithmetic over integers is an integer", (call,), operands)
    if not all(typing.exact_numeric for typing in known):
        return _unknown(call, "An operand is not a number")
    if len(known) == 1:
        return Result(known[0], "Negation keeps the type of an exact number", (call,), operands)
    return Result(_DECIMAL_EXPRESSION, "Arithmetic over exact numbers is a decimal", (call,), operands)


@analysis(Stratum.COMPARISON)
def exact_comparison(left: ir.ScalarExpr, right: ir.ScalarExpr) -> Result[bool]:
    """Whether `left = right` compares their values without a lossy coercion."""
    first, second = scalar_typing(left), scalar_typing(right)
    premises = [first, second]
    match left.closed, right.closed:
        case ir.ColumnRef(column=one), ir.ColumnRef(column=other) if one is other:
            return Result(True, "A column equals itself", (left, right))
        case _:
            pass
    a, b = first.value, second.value
    if a is None or b is None:
        return Result(False, "A type is not known", (left, right), premises)
    if a.binary_text and b.binary_text:
        return Result(True, "Text compared by identity on both sides", (left, right), premises)
    if a.identity_comparison and b.identity_comparison and a.comparison_type == b.comparison_type:
        return Result(True, "Both sides have one type whose equal values are identical", (left, right), premises)
    if a.exact_numeric and b.exact_numeric:
        return Result(True, "Exact numbers compare by value whatever their width or scale", (left, right), premises)
    if _string_literal(left) and b.temporal and b.identity_comparison or _string_literal(right) and a.temporal and a.identity_comparison:
        return Result(True, "A string literal is read as the date or time it is compared with", (left, right), premises)
    if a.identity_comparison and b.identity_comparison and (table := a.casts or b.casts) is not None:
        kind, why = table.compared(a, b)
        if kind == "widening":
            return Result(True, f"The comparison widens a side: {why}", (left, right), premises)
    return Result(False, "The comparison may coerce a side and lose what tells values apart", (left, right), premises)


@analysis(Stratum.COMPARISON)
def fixes(bound: ir.ScalarExpr, value: ir.ScalarExpr) -> Result[bool]:
    """Whether `bound = value` fixes `bound`: once `value` is known, at most
    one value of `bound` makes it TRUE (ADR 0009). An equal comparison
    (`exact_comparison`) does. So does one where the engine casts one side
    into the other's type, keeping different values different (the dialect's
    cast table, `ir.CastTable.compared`), and both compare by identity:
    `day = ts` compares the date's midnight, so a timestamp equals at most one
    date and a date at most one timestamp. Each side fixes the other, though
    they are not equal."""
    exact = exact_comparison(bound, value)
    if exact.value:
        return Result(True, "An equal comparison fixes each side", (bound, value), [exact])
    first, second = scalar_typing(bound), scalar_typing(value)
    premises = [exact, first, second]
    a, b = first.value, second.value
    if a is not None and b is not None and a.identity_comparison and b.identity_comparison and (table := a.casts or b.casts) is not None:
        kind, why = table.compared(a, b)
        if kind != "lossy":
            return Result(True, f"The comparison casts a side: {why}", (bound, value), premises)
    return Result(False, "The comparison may coerce a side and lose what tells values apart", (bound, value), premises)


@analysis(Stratum.COMPARISON)
def call_properties(call: ir.Call) -> Result[ir.CallProperties]:
    """`call`'s Builtin's properties, given each argument's derived type and
    literal value and the call's own type (ADR 0011)."""
    typed = [scalar_typing(argument) for argument in call.arguments]
    result = scalar_typing(call)
    summaries = tuple(
        ir.Argument(typing.value, argument.value if isinstance(argument, ir.Constant) else None)
        for argument, typing in zip(call.arguments, typed)
    )
    properties = call.function.properties(summaries, result.value)
    return Result(properties, properties.reason, (call,), [*typed, result])


@analysis(Stratum.COMPARISON)
def reflected_operand(expression: ir.ScalarExpr) -> Result[ir.ScalarExpr]:
    """The innermost expression `expression` is a one-to-one function of:
    through each Builtin call whose arguments but one are constant and that
    reflects equality in that one (`call_properties`: `x + 1`, `-x`, `2 * x`
    over exact numbers), down to the first expression that is not such a
    call; `expression` itself when it is not one."""
    match expression.closed:
        case ir.Call(arguments=arguments) as call:
            varying = [position for position, argument in enumerate(arguments) if ir.determinants(argument) != ()]
            if len(varying) != 1:
                return Result(expression, "Not a function of one argument, the others constant", (expression,))
            properties = call_properties(call)
            if not properties.value.reflects[varying[0]]:
                return Result(expression, properties.value.reason, (expression,), [properties])
            inner = reflected_operand(arguments[varying[0]])
            return Result(inner.value, properties.value.reason, (expression,), [properties, inner])
        case _:
            return Result(expression, "Not a call of a Builtin", (expression,))


def reflected_column(expression: ir.ScalarExpr) -> Result[ir.OutputColumn | None]:
    """The one column `expression` is a one-to-one function of: the column
    itself, or one reached through calls that reflect equality
    (`reflected_operand`); None when there is none."""
    operand = reflected_operand(expression)
    match operand.value.closed:
        case ir.ColumnRef(column=column):
            return Result(column, "One-to-one in one column", (expression,), [operand])
        case _:
            return Result(None, "Not one-to-one in a column", (expression,), [operand])


def stopping_call(expression: ir.ScalarExpr) -> tuple[ir.Call, str] | None:
    """Where the walk of `reflected_operand` stops short of a column, when it
    stops at a call of one varying argument that does not reflect equality:
    that call and its property function's reason. None when it reaches a
    column, or stops at anything else."""
    stop = reflected_operand(expression).value.closed
    match stop:
        case ir.Call(arguments=arguments):
            if sum(ir.determinants(argument) != () for argument in arguments) != 1:
                return None
            return stop, call_properties(stop).value.reason
        case _:
            return None


@analysis(Stratum.COMPARISON)
def respects_equality(expression: ir.ScalarExpr, column: ir.OutputColumn) -> Result[bool]:
    """Whether `expression` gives equal values for rows whose values of
    `column` compare equal, its other columns fixed: whether its value is
    determined by `column`'s, up to the equality its type compares by (ADR
    0011, "respects equality").

    Any pure function of a column compared by identity does: equal values are
    identical. Otherwise each call on the way to the column must respect
    equality in the argument that leads there (`call_properties`), and the
    nodes with no property function do where it is clear they do: IS NULL
    and IS NOT NULL always (equal values are both NULL or both not); AND and
    OR of booleans; a comparison or IN whose sides compare alike (`_alike`);
    COALESCE and a simple CASE when each value they may return compares as
    their result does, and a CASE's operand alike with its WHEN values. An
    unmodelled function, or composite elements, need not."""
    inputs = ir.determinants(expression)
    if inputs is None:
        return Result(False, "Not a function of the columns it reads", (expression,))
    if column not in inputs:
        return Result(True, "Does not read the column", (expression, column))
    typing = _column_typing(column)
    if typing.value is not None and typing.value.identity_comparison:
        return Result(True, "A pure function of a column compared by identity: equal values are identical", (expression, column), [typing])
    expression = expression.closed
    match expression:
        case ir.ColumnRef() | ir.Constant() | ir.NullLiteral():
            return Result(True, "The column itself", (expression, column))
        case ir.Call(arguments=arguments):
            properties = call_properties(expression)
            parts: list[Result[bool]] = []
            for argument, respects in zip(arguments, properties.value.respects):
                if column not in (ir.determinants(argument) or ()):
                    continue
                if not respects:
                    why = f"{expression.description} may tell apart values that compare equal"
                    return Result(False, why, (expression, column), [properties, typing])
                parts.append(respects_equality(argument, column))
            return _respected(expression, column, parts, "Each call on the way respects equality", [properties])
        case ir.IsNull(operand=operand) | ir.IsNotNull(operand=operand):
            return _respected(expression, column, [respects_equality(operand, column)], "Equal values are both NULL or both not")
        case ir.And(parts=operands) | ir.Or(parts=operands):
            return _respected(expression, column, [respects_equality(part, column) for part in operands], "A function of booleans")
        case ir.Equality(left=left, right=right) | ir.NullSafeEquality(left=left, right=right):
            return _compared(expression, column, (left, right))
        case ir.InList(operand=operand, values=values):
            return _compared(expression, column, (operand, *values))
        case ir.Coalesce(arguments=arguments):
            return _returned(expression, column, (), arguments)
        case ir.SimpleCase(operand=operand, whens=whens, thens=thens, default=default):
            return _returned(expression, column, (operand, *whens), (*thens, default))
        case ir.OpaquePureFunction(description=description):
            why = f"{description} may tell apart values that compare equal: sqlassert does not model it"
            return Result(False, why, (expression, column), [typing])
        case ir.Elements() | ir.OpaqueExpression() | ir.Count() | ir.AnyAggregate() | ir.Accumulation():
            return Result(False, "Its value is not known to follow the column's", (expression, column), [typing])
        case _:
            assert_never(expression)


def _respected(
    expression: ir.ScalarExpr, column: ir.OutputColumn, parts: Sequence[Result[bool]], reason: str, premises: Sequence[Result] = (),
) -> Result[bool]:
    failed = next((part for part in parts if not part.value), None)
    if failed is not None:
        return Result(False, _why(failed), (expression, column), [*premises, failed])
    return Result(True, reason, (expression, column), [*premises, *parts])


def _why(result: Result) -> str:
    """A result's own reason, under the claim an analysis wraps it in."""
    while result.kind == "claim" and result.premises:
        result = result.premises[0]
    return result.reason


def _alike(a: ir.ValueTyping | None, b: ir.ValueTyping | None) -> bool:
    """Whether values of `a`, compared with or turned into values of `b`,
    keep the equality they compare by: `a` compares by identity, or both are
    text (of the one default collation), both floats, or one type."""
    if a is None or b is None:
        return False
    return a.identity_comparison or a.text and b.text or a.floating and b.floating or a.comparison_type == b.comparison_type


def _compared(expression: ir.ScalarExpr, column: ir.OutputColumn, operands: Sequence[ir.ScalarExpr]) -> Result[bool]:
    """A comparison of `operands` respects equality in `column` when each
    operand that reads it does, and compares alike with every other operand."""
    typings = [scalar_typing(operand).value for operand in operands]
    for operand, typing in zip(operands, typings):
        if column in (ir.determinants(operand) or ()) and not all(_alike(typing, other) for other in typings):
            why = f"{expression.origin.detail or 'A comparison'} may compare its sides differently from how they compare alone"
            return Result(False, why, (expression, column))
    parts = [respects_equality(operand, column) for operand in operands]
    return _respected(expression, column, parts, "A comparison of sides that compare alike")


def _returned(
    expression: ir.ScalarExpr, column: ir.OutputColumn, compared: Sequence[ir.ScalarExpr], results: Sequence[ir.ScalarExpr],
) -> Result[bool]:
    """COALESCE or a simple CASE: the `compared` operands (a CASE's operand
    and WHEN values) compare alike, and each of `results` compares as the
    expression's own result does."""
    typings = [scalar_typing(operand).value for operand in compared]
    result = scalar_typing(expression).value
    alike = all(
        all(_alike(typing, other) for other in typings) for operand, typing in zip(compared, typings) if column in (ir.determinants(operand) or ())
    ) and all(_alike(scalar_typing(value).value, result) for value in results if column in (ir.determinants(value) or ()))
    if not alike:
        why = f"{expression.origin.detail or 'A COALESCE or CASE'} may turn values that compare equal into ones that do not"
        return Result(False, why, (expression, column))
    parts = [respects_equality(operand, column) for operand in (*compared, *results)]
    return _respected(expression, column, parts, "Each value it returns respects equality")


def respected_inputs(expression: ir.ScalarExpr) -> Result[tuple[ir.OutputColumn, ...] | None]:
    """The columns `expression` is determined by (`ir.determinants`), when it
    respects equality in each (`respects_equality`); None when it does not, or
    is not a function of its columns."""
    inputs = ir.determinants(expression)
    if inputs is None:
        return Result(None, "Not a function of the columns it reads", (expression,))
    parts = [respects_equality(expression, column) for column in inputs]
    failed = next((part for part in parts if not part.value), None)
    if failed is not None:
        return Result(None, _why(failed), (expression,), [failed])
    return Result(inputs, "Determined by the columns it reads", (expression,), parts)


def _widest_integer(typings: Sequence[ir.ValueTyping]) -> ir.ValueTyping | None:
    """The widest of `typings`, when each is a signed integer type: an integer
    type is all that every engine promotes them to."""
    if not typings or any(typing.integer is None for typing in typings):
        return None
    return max(typings, key=lambda typing: typing.integer or 0)


def _string_literal(expression: ir.ScalarExpr) -> bool:
    match expression.closed:
        case ir.Constant(value=ir.LiteralValue(type="string")):
            return True
        case _:
            return False


def column_ref(column: ir.OutputColumn) -> ir.ColumnRef:
    """A reference to `column`, to ask `exact_comparison` of it."""
    return ir.ColumnRef(origin=column.origin, column=column)


# Questions about one column's type -------------------------------------------


def _comparison_type(column: ir.OutputColumn) -> Result[str | None]:
    typing = _column_typing(column)
    return Result(None if typing.value is None else typing.value.comparison_type, "Comparison type", (column,), [typing])


def _identity_comparison(column: ir.OutputColumn) -> Result[bool]:
    """Whether equal values of `column` are identical."""
    typing = _column_typing(column)
    return Result(typing.value is not None and typing.value.identity_comparison, "Type compares by identity", (column,), [typing])


def _binary_text(column: ir.OutputColumn) -> Result[bool]:
    """Whether `column` is text compared by identity."""
    typing = _column_typing(column)
    return Result(typing.value is not None and typing.value.binary_text, "Text compared by identity", (column,), [typing])


def _boolean(column: ir.OutputColumn) -> bool:
    typing = _column_typing(column).value
    return typing is not None and typing.comparison_type == "BOOLEAN"


def _signed_integer(column: ir.OutputColumn) -> bool:
    typing = _column_typing(column).value
    return typing is not None and typing.integer is not None
