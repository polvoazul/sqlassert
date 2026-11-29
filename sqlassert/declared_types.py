"""How a SQL type compares: the `ir.ValueTyping` of a column declared with it,
of a CAST's target, and of a type a dialect's function table names
(`sqlassert/functions/`). One place, so a declared column and a function's
result type of the same SQL type compare alike."""

from __future__ import annotations

from functools import cache

from sqlglot import exp

from sqlassert import ir
from sqlassert.dialects import DialectSemantics, semantics

TEXT_TYPES = {exp.DataType.Type.VARCHAR, exp.DataType.Type.TEXT}


def declared_typing(kind: exp.DataType, dialect: str) -> ir.ValueTyping | None:
    """How a column declared with `kind` compares in `dialect`; None when it has no comparison type."""
    return column_typing(exp.ColumnDef(kind=kind), dialect)


def column_typing(definition: exp.ColumnDef, dialect: str) -> ir.ValueTyping | None:
    meaning = semantics(dialect)
    comparison_type = _comparison_type(definition, dialect, meaning)
    if comparison_type is None:
        return None
    kind = definition.args["kind"]
    family = _FAMILIES.get(kind.this)
    parameters = _parameters(kind)
    length = precision = scale = None
    match family:
        case "text" if kind.expressions:
            # A length that is not a number (`VARCHAR(MAX)`) is 0: some length, not known to hold the value.
            length = parameters[0] if parameters else 0
        case "decimal" if parameters:
            precision, scale = parameters[0], parameters[1] if len(parameters) > 1 else 0
        case "time" | "timestamp" | "timestamptz" if parameters:
            precision = parameters[0]
        case _:
            pass
    return ir.ValueTyping(
        comparison_type, _is_binary_text(definition, meaning), _identity_comparison(definition, dialect, meaning), _exact_numeric(definition, meaning),
        floating=kind.this in FLOATS, integer=_INTEGER_RANK.get(kind.this),
        text=kind.this in exp.DataType.TEXT_TYPES, temporal=kind.this in exp.DataType.TEMPORAL_TYPES,
        family=family, length=length, precision=precision, scale=scale, casts=cast_table(meaning),
    )


@cache
def cast_table(meaning: DialectSemantics) -> ir.CastTable:
    """The dialect's cast table (`DialectSemantics.casts`), one per dialect."""
    return ir.CastTable(meaning.casts)


def _comparison_type(definition: exp.ColumnDef, dialect: str, meaning: DialectSemantics) -> str | None:
    kind = definition.args.get("kind")
    if not isinstance(kind, exp.DataType):
        return None
    if _unscaled_decimal(kind, meaning):
        return None
    return _type_name(kind, dialect)


def _type_name(kind: exp.DataType, dialect: str) -> str:
    """The name two values of one comparison type share: the type's SQL,
    without a date or time type's parameters. TIMESTAMP(3) holds values
    TIMESTAMP(6) holds unchanged, so they compare as one type (ADR 0009)."""
    if kind.this in exp.DataType.TEMPORAL_TYPES and kind.expressions:
        kind = kind.copy()
        kind.set("expressions", [])
    return kind.sql(dialect=dialect)


def _identity_comparison(definition: exp.ColumnDef, dialect: str, meaning: DialectSemantics) -> bool:
    """Declared with a type whose equal values are identical (text only
    when compared by identity)."""
    kind = definition.args.get("kind")
    if not (_comparison_type(definition, dialect, meaning) is not None and isinstance(kind, exp.DataType)):
        return False
    if kind.this == exp.DataType.Type.TIMESTAMPTZ:
        return meaning.zoned_timestamp_is_instant
    if kind.this in exp.DataType.TEXT_TYPES:
        return _is_binary_text(definition, meaning)
    return kind.this in _IDENTITY_TYPES


def _exact_numeric(definition: exp.ColumnDef, meaning: DialectSemantics) -> bool:
    kind = definition.args.get("kind")
    return isinstance(kind, exp.DataType) and kind.this in _EXACT_NUMERIC_TYPES and not _unscaled_decimal(kind, meaning)


def _unscaled_decimal(kind: exp.DataType, meaning: DialectSemantics) -> bool:
    """A Postgres NUMERIC with no scale: 1.0 and 1.00 are equal values that differ."""
    return meaning.unscaled_decimal and kind.this == exp.DataType.Type.DECIMAL and not kind.expressions


def _is_binary_text(definition: exp.ColumnDef, meaning: DialectSemantics) -> bool:
    """Declared VARCHAR or TEXT in a dialect whose default collation is
    binary: compared by identity. CHAR is not: it ignores trailing spaces
    when compared."""
    kind = definition.args.get("kind")
    return isinstance(kind, exp.DataType) and kind.this in TEXT_TYPES and meaning.text_is_binary


def _parameters(kind: exp.DataType) -> tuple[int, ...]:
    """A type's numeric parameters (`DECIMAL(10, 2)`: 10, 2), or none when one is not a number."""
    try:
        return tuple(int(parameter.sql()) for parameter in kind.expressions)
    except ValueError:
        return ()


# The signed integer types, by width (`ir.ValueTyping.integer`).
_INTEGER_RANK = {
    exp.DataType.Type.TINYINT: 0, exp.DataType.Type.SMALLINT: 1, exp.DataType.Type.MEDIUMINT: 2, exp.DataType.Type.INT: 3,
    exp.DataType.Type.BIGINT: 4, exp.DataType.Type.INT128: 5, exp.DataType.Type.INT256: 6,
}

# The floating-point types: REAL, FLOAT and DOUBLE in any spelling.
FLOATS = {exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE, exp.DataType.Type.UDOUBLE}

# The digits of a number literal past which DuckDB's type for it is a DOUBLE.
EXACT_LITERAL_DIGITS = 38


# Types whose equal values are identical: no collation (text has a comparison
# type only when compared by identity), no signed zero or NaN, no two
# spellings of one interval.
_IDENTITY_TYPES = {
    *exp.DataType.INTEGER_TYPES, *exp.DataType.TEXT_TYPES,
    exp.DataType.Type.DECIMAL, exp.DataType.Type.BOOLEAN, exp.DataType.Type.DATE, exp.DataType.Type.TIME,
    exp.DataType.Type.TIMESTAMP, exp.DataType.Type.UUID,
    # Timestamps without a zone, as each dialect spells them (DuckDB's TIMESTAMP is TIMESTAMPNTZ).
    exp.DataType.Type.TIMESTAMPNTZ, exp.DataType.Type.TIMESTAMP_S, exp.DataType.Type.TIMESTAMP_MS, exp.DataType.Type.TIMESTAMP_NS,
    exp.DataType.Type.DATETIME, exp.DataType.Type.DATETIME64,
}

_EXACT_NUMERIC_TYPES = {*exp.DataType.INTEGER_TYPES, exp.DataType.Type.DECIMAL}

# The family of each type a cast table classifies (`ir.TypeFamily`): signed
# integers, decimals, floats, VARCHAR and TEXT (not CHAR, which pads), and the
# date, time and timestamp types, with and without a zone.
_T = exp.DataType.Type
_FAMILIES: dict[exp.DataType.Type, ir.TypeFamily] = {
    **dict.fromkeys(_INTEGER_RANK, "integer"), _T.DECIMAL: "decimal", **dict.fromkeys(FLOATS, "float"),
    _T.VARCHAR: "text", _T.TEXT: "text", _T.BOOLEAN: "boolean", _T.UUID: "uuid",
    _T.DATE: "date", _T.DATE32: "date", _T.TIME: "time",
    **dict.fromkeys((
        _T.TIMESTAMP, _T.TIMESTAMPNTZ, _T.TIMESTAMP_S, _T.TIMESTAMP_MS, _T.TIMESTAMP_NS,
        _T.DATETIME, _T.DATETIME2, _T.DATETIME64, _T.SMALLDATETIME,
    ), "timestamp"),
    _T.TIMESTAMPTZ: "timestamptz", _T.TIMESTAMPLTZ: "timestamptz",
    _T.INTERVAL: "interval",
    **dict.fromkeys((_T.BINARY, _T.VARBINARY, _T.BLOB, _T.TINYBLOB, _T.MEDIUMBLOB, _T.LONGBLOB), "bytes"),
    **dict.fromkeys((_T.JSON, _T.JSONB), "json"), **dict.fromkeys((_T.ARRAY, _T.LIST), "array"), _T.STRUCT: "struct",
    **dict.fromkeys((_T.GEOGRAPHY, _T.GEOMETRY), "geography"),
}
