"""The function table (`sqlassert/functions/table.py`): every entry decides every
modelled dialect, and what its typing says of the arguments' types."""

from __future__ import annotations

import pytest
import sqlglot
from sqlglot import exp

from sqlassert import functions, ir
from sqlassert.declared_types import declared_typing
from sqlassert.dialects import MODELLED_DIALECTS, semantics
from sqlassert.sql_parse import sqlassert_dialect
from sqlassert.functions import table
from sqlassert.functions.load import _entries


def _names(typing: table.Typing) -> list[str]:
    match typing:
        case str():
            return [typing]
        case table.OnArg(branches=branches, otherwise=otherwise):
            return [name for branch in (*branches.values(), otherwise) for name in _names(branch)]
        case _:
            return []


def test_the_table_decides_exactly_the_modelled_dialects():
    assert set(table.DIALECTS) == MODELLED_DIALECTS
    for function in functions.FUNCTIONS:
        assert set(function.keywords) == MODELLED_DIALECTS, function.key


def test_a_missing_keyword_is_an_error():
    keywords = dict.fromkeys(table.DIALECTS, table.UNDECIDED)
    del keywords["trino"]

    with pytest.raises(TypeError, match="keywords must be exactly"):
        table.Function(exp.Abs, table.STRICT, signatures=[("this",)], example="abs(-1)", **keywords)  # ty: ignore[no-matching-overload]


def test_per_dialect_properties_pair_a_property_function_with_every_keyword():
    with pytest.raises(TypeError, match="PER_DIALECT"):
        table.Function(  # ty: ignore[no-matching-overload]
            exp.Abs, table.PER_DIALECT, signatures=[("this",)], example="abs(-1)", **dict.fromkeys(table.DIALECTS, table.UNDECIDED),
        )


@pytest.mark.parametrize("dialect", sorted(MODELLED_DIALECTS))
def test_every_entry_loads_and_every_type_name_builds(dialect: str):
    assert _entries(dialect, semantics(dialect)).keys() >= {function.key for function in functions.FUNCTIONS if not isinstance(function.properties, table.PerDialect)}
    for function in functions.FUNCTIONS:
        for name in _names(functions.keyword(function, dialect)):
            assert exp.DataType.build(name, dialect=dialect) is not None, (function.key, name)


def _typing(dialect: str, sql: str, *arguments: ir.Argument) -> ir.ValueTyping | None:
    found = functions.call(dialect, sqlglot.parse_one(sql, read=dialect))
    assert found is not None
    return found[0].typing(arguments)[0]


def _argument(name: str, dialect: str = "duckdb") -> ir.Argument:
    return ir.Argument(declared_typing(exp.DataType.build(name, dialect=dialect), dialect))


def test_arithmetic_is_the_widest_integer_a_float_or_a_decimal_of_no_claimed_precision():
    integer, big, decimal, double = _argument("INTEGER"), _argument("BIGINT"), _argument("DECIMAL(10, 2)"), _argument("DOUBLE")

    widest = _typing("duckdb", "a + b", integer, big)
    contaminated = _typing("duckdb", "a * b", integer, double)
    exact = _typing("duckdb", "a - b", decimal, integer)

    assert widest is not None and widest.comparison_type == "BIGINT"
    assert contaminated is not None and contaminated.floating
    assert exact is not None and exact.comparison_type == "DECIMAL EXPRESSION"
    assert _typing("duckdb", "a + b", integer, ir.Argument()) is None
    assert _typing("duckdb", "a + b", integer, _argument("VARCHAR")) is None


def test_a_family_keyed_result_ignores_parameters_and_follows_the_argument():
    # Postgres's `ln` of an integer or a float is a DOUBLE PRECISION; of a text it has no type.
    doubled = _typing("postgres", "ln(a)", _argument("BIGINT", "postgres"))
    assert doubled is not None and doubled.comparison_type == "DOUBLE PRECISION"
    assert _typing("postgres", "ln(a)", _argument("VARCHAR", "postgres")) is None
    # `abs` keeps its argument's type, parameters included.
    kept = _typing("duckdb", "abs(a)", _argument("DECIMAL(10, 2)"))
    assert kept is not None and kept.scale == 2


def test_a_function_without_a_result_type_is_untyped_and_one_with_is_typed():
    for dialect, typed in (("sqlite", False), ("duckdb", True)):
        found = functions.call(dialect, exp.Abs(this=exp.column("a")))
        assert found is not None and found[0].typed is typed


# The number of keywords still `UNDECIDED`: it may only fall (issue 81, target 5).
PINNED_UNDECIDED = 0


def test_the_undecided_keywords_only_fall():
    undecided = [
        (function.key, dialect) for function in functions.FUNCTIONS for dialect in table.DIALECTS
        if isinstance(functions.keyword(function, dialect), table.Undecided)
    ]

    assert len(undecided) <= PINNED_UNDECIDED, undecided


def _item(sql: str, dialect: str) -> exp.Expr:
    select = sqlglot.parse_one("SELECT " + sql, read=sqlassert_dialect(dialect))
    assert isinstance(select, exp.Select)
    return select.expressions[0]


def _reaches(function: table.Function, dialect: str) -> bool:
    """Whether the example, read in its spelling's dialect (DuckDB's), is the
    entry's node when written in `dialect`, or when the same text is read in it."""
    source = _item(function.example, function.spelling)
    found = []
    for read in (lambda: _item(source.sql(dialect=sqlassert_dialect(dialect)), dialect), lambda: _item(function.example, dialect)):
        try:
            found.append(functions.key(read()))
        except Exception as error:  # noqa: BLE001 - a dialect that cannot write or read it
            found.append(type(error).__name__)
    return function.key in found


def test_every_example_is_its_node_in_every_dialect_it_reaches():
    """The node is reached in every dialect not UNREACHABLE, ABSENT included
    (the engine lacks the function, but its SQL lowers to the node)."""
    failures = [
        (function.key, dialect) for function in functions.FUNCTIONS for dialect in table.DIALECTS
        if not isinstance(functions.keyword(function, dialect), table.Unreachable) and not _reaches(function, dialect)
    ]

    assert failures == []


def test_an_unreachable_node_is_not_reached():
    """UNREACHABLE only where no SQL of the dialect is the node: else it is ABSENT or typed."""
    failures = [
        (function.key, dialect) for function in functions.FUNCTIONS for dialect in table.DIALECTS
        if isinstance(functions.keyword(function, dialect), table.Unreachable) and _reaches(function, dialect)
    ]

    assert failures == []
