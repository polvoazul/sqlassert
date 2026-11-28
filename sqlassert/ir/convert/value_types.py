"""Types: how a declared column, a CAST, a literal, or a call whose result type
the dialect fixes compares (`ir.ValueTyping`), and the declared SQL types
hazards read."""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import cache
from typing import TYPE_CHECKING, assert_never

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.dialects import DialectSemantics
from sqlassert.provenance import Origin
from sqlassert.ir.convert.shared import _TEXT_TYPES

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _ValueTypes:
    def _comparison_type(self: IrParser, definition: exp.ColumnDef) -> str | None:
        kind = definition.args.get("kind")
        if not isinstance(kind, exp.DataType):
            return None
        if self._unscaled_decimal(kind):
            return None
        return self._type_name(kind)

    def _type_name(self: IrParser, kind: exp.DataType) -> str:
        """The name two values of one comparison type share: the type's SQL,
        without a date or time type's parameters. TIMESTAMP(3) holds values
        TIMESTAMP(6) holds unchanged, so they compare as one type (ADR 0009)."""
        if kind.this in exp.DataType.TEMPORAL_TYPES and kind.expressions:
            kind = kind.copy()
            kind.set("expressions", [])
        return kind.sql(dialect=self.dialect)

    def _identity_comparison(self: IrParser, definition: exp.ColumnDef) -> bool:
        """Declared with a type whose equal values are identical (text only
        when compared by identity)."""
        kind = definition.args.get("kind")
        if not (self._comparison_type(definition) is not None and isinstance(kind, exp.DataType)):
            return False
        if kind.this == exp.DataType.Type.TIMESTAMPTZ:
            return self.semantics.zoned_timestamp_is_instant
        if kind.this in exp.DataType.TEXT_TYPES:
            return self._is_binary_text(definition)
        return kind.this in _IDENTITY_TYPES

    def _exact_numeric(self: IrParser, definition: exp.ColumnDef) -> bool:
        kind = definition.args.get("kind")
        return isinstance(kind, exp.DataType) and kind.this in _EXACT_NUMERIC_TYPES and not self._unscaled_decimal(kind)

    def _unscaled_decimal(self: IrParser, kind: exp.DataType) -> bool:
        """A Postgres NUMERIC with no scale: 1.0 and 1.00 are equal values that differ."""
        return self.semantics.unscaled_decimal and kind.this == exp.DataType.Type.DECIMAL and not kind.expressions

    def _is_binary_text(self: IrParser, definition: exp.ColumnDef) -> bool:
        """Declared VARCHAR or TEXT in a dialect whose default collation is
        binary: compared by identity. CHAR is not: it ignores trailing spaces
        when compared."""
        kind = definition.args.get("kind")
        return isinstance(kind, exp.DataType) and kind.this in _TEXT_TYPES and self.semantics.text_is_binary

    def _declared_typing(self: IrParser, kind: exp.DataType) -> ir.ValueTyping | None:
        """How a column declared with `kind` compares; None when it has no comparison type."""
        return self._typing_of_declaration(exp.ColumnDef(kind=kind))

    def _typing_of_declaration(self: IrParser, definition: exp.ColumnDef) -> ir.ValueTyping | None:
        comparison_type = self._comparison_type(definition)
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
            comparison_type, self._is_binary_text(definition), self._identity_comparison(definition), self._exact_numeric(definition),
            floating=kind.this in _FLOATS, integer=_INTEGER_RANK.get(kind.this),
            text=kind.this in exp.DataType.TEXT_TYPES, temporal=kind.this in exp.DataType.TEMPORAL_TYPES,
            family=family, length=length, precision=precision, scale=scale, casts=cast_table(self.semantics),
        )

    def _cast_typing(self: IrParser, cast: exp.Cast) -> ir.ValueTyping | None:
        """A CAST (TRY_CAST too: a failure is NULL, which equals nothing) has the
        type it names, text included: text compares under the engine's default
        collation (docs/dialects.md), whatever the operand was."""
        return self._declared_typing(cast.to)

    def _fixed_typing(self: IrParser, expression: Expr) -> ir.ValueTyping | None:
        """The type of a call whose result type the dialect fixes (`_result_type`)."""
        kind = self._result_type(expression)
        return None if kind is None else self._declared_typing(kind)

    def _literal_typing(self: IrParser, literal: ir.LiteralValue | None) -> ir.ValueTyping | None:
        """How a literal compares, from the type the dialect gives one of its kind.

        A string is text (by identity where the dialect's is); a boolean a
        BOOLEAN; an integer an INT where it fits, else a BIGINT, and a decimal
        beyond BIGINT or written with a point, or an exponent, the type
        `DialectSemantics.literal_types` names for it (a float is
        `floating`), or none where the dialect's is not claimed. A number
        of more than 38 digits is none: DuckDB turns it into a DOUBLE."""
        if literal is None:
            return None
        match literal.type:
            case "string":
                return self._declared_typing(exp.DataType.build("TEXT", dialect=self.dialect))
            case "boolean":
                return self._declared_typing(exp.DataType.build("BOOLEAN", dialect=self.dialect))
            case "numeric":
                pass
            case _:
                assert_never(literal.type)
        text = literal.text
        if re.fullmatch(r"-?[0-9]+", text):
            if -(2**31) <= int(text) < 2**31:
                return self._declared_typing(exp.DataType.build("INT", dialect=self.dialect))
            if -(2**63) <= int(text) < 2**63:
                return self._declared_typing(exp.DataType.build("BIGINT", dialect=self.dialect))
            kind = "decimal"
        else:
            kind = "exponent" if "e" in text.lower() else "decimal"
        if sum(character.isdigit() for character in text.split("e")[0].split("E")[0]) > _EXACT_LITERAL_DIGITS:
            return None
        name = dict(self.semantics.literal_types).get(kind)
        if name is None:
            return None
        declared = exp.DataType.build(name, dialect=self.dialect)
        if declared.this in _FLOATS:
            return self._declared_typing(declared)
        # An exact number is compared by value. A literal is one value, so its
        # scale (PostgreSQL's NUMERIC keeps the one written) does not matter.
        return ir.ValueTyping("DECIMAL LITERAL", False, True, True, casts=cast_table(self.semantics))

    def _constant(self: IrParser, origin: Origin, value: ir.LiteralValue | None) -> ir.Constant:
        return ir.Constant(origin=origin, value=value, typing=self._literal_typing(value))

    def _result_type(self: IrParser, expression: Expr) -> exp.DataType | None:
        """The type the dialect returns for `expression`, a call of a function
        whose result type does not depend on its arguments' (`DialectSemantics.result_types`)."""
        name = dict(self.semantics.result_types).get(_function_key(expression))
        return exp.DataType.build(name, dialect=self.dialect) if name is not None else None

    def _argument_typing(self: IrParser, expression: Expr, arguments: Sequence[Expr]) -> ir.ArgumentTyping | None:
        """How the type of `expression` follows one of its `arguments` (the
        SQLGlot nodes lowered, in order), where the dialect says it does
        (`DialectSemantics.argument_result_types`)."""
        key = _function_key(expression)
        for node, argument, mapping in self.semantics.argument_result_types:
            value = expression.args.get(argument)
            if node != key or not isinstance(value, Expr):
                continue
            position = next((index for index, candidate in enumerate(arguments) if candidate is value), None)
            if position is None:
                return None
            results = []
            for argument_type, result_type in mapping:
                if argument_type == "*":
                    continue
                typing = self._declared_typing(exp.DataType.build(result_type, dialect=self.dialect))
                if typing is not None:
                    results.append((exp.DataType.build(argument_type, dialect=self.dialect).sql(dialect=self.dialect), typing))
            return ir.ArgumentTyping(position, tuple(results), keeps=("*", "=") in mapping)
        return None

    def _declared_type(self: IrParser, expression: ir.ScalarExpr, *, through_sets: bool = True) -> exp.DataType | None:
        """The type a CREATE TABLE declares for the column `expression` reads,
        through every column that passes it on. A set operation passes on its
        left input's type, which hazard checks want; `through_sets=False`
        stops there instead, for a rewrite that the right input's values must
        also satisfy."""
        while isinstance(expression, ir.ColumnRef):
            column = expression.column
            if not through_sets and column in self._set_outputs:
                return None
            if column in self._declared_types:
                return self._declared_types[column]
            expression = column.scalar_expr
        return None


@cache
def cast_table(meaning: DialectSemantics) -> ir.CastTable:
    """The dialect's cast table (`DialectSemantics.casts`), one per dialect."""
    return ir.CastTable(meaning.casts)


def _parameters(kind: exp.DataType) -> tuple[int, ...]:
    """A type's numeric parameters (`DECIMAL(10, 2)`: 10, 2), or none when one is not a number."""
    try:
        return tuple(int(parameter.sql()) for parameter in kind.expressions)
    except ValueError:
        return ()


def _function_key(expression: Expr) -> str:
    """The key of a function call in `DialectSemantics.result_types`: its
    SQLGlot node, or `Anonymous:<lowercase name>` for one SQLGlot does not know."""
    if isinstance(expression, exp.Anonymous):
        return f"Anonymous:{expression.name.lower()}"
    return type(expression).__name__


# The signed integer types, by width (`ir.ValueTyping.integer`).
_INTEGER_RANK = {
    exp.DataType.Type.TINYINT: 0, exp.DataType.Type.SMALLINT: 1, exp.DataType.Type.MEDIUMINT: 2, exp.DataType.Type.INT: 3,
    exp.DataType.Type.BIGINT: 4, exp.DataType.Type.INT128: 5, exp.DataType.Type.INT256: 6,
}

# The floating-point types: REAL, FLOAT and DOUBLE in any spelling.
_FLOATS = {exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE, exp.DataType.Type.UDOUBLE}

# The digits of a number literal past which DuckDB's type for it is a DOUBLE.
_EXACT_LITERAL_DIGITS = 38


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
    **dict.fromkeys(_INTEGER_RANK, "integer"), _T.DECIMAL: "decimal", **dict.fromkeys(_FLOATS, "float"),
    _T.VARCHAR: "text", _T.TEXT: "text", _T.BOOLEAN: "boolean", _T.UUID: "uuid",
    _T.DATE: "date", _T.DATE32: "date", _T.TIME: "time",
    **dict.fromkeys((
        _T.TIMESTAMP, _T.TIMESTAMPNTZ, _T.TIMESTAMP_S, _T.TIMESTAMP_MS, _T.TIMESTAMP_NS,
        _T.DATETIME, _T.DATETIME2, _T.DATETIME64, _T.SMALLDATETIME,
    ), "timestamp"),
    _T.TIMESTAMPTZ: "timestamptz", _T.TIMESTAMPLTZ: "timestamptz",
}
