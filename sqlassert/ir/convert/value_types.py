"""Types: how a CAST or a literal compares (`ir.ValueTyping`; a declared
column's and a function's are `declared_types`), and the declared SQL types
hazards read."""

from __future__ import annotations

import re
from functools import cache
from typing import TYPE_CHECKING, assert_never

from sqlglot import exp

from sqlassert import ir
from sqlassert.declared_types import EXACT_LITERAL_DIGITS, FLOATS, cast_table, declared_typing
from sqlassert.provenance import Origin

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _ValueTypes:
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
                return named_typing("TEXT", self.dialect)
            case "boolean":
                return named_typing("BOOLEAN", self.dialect)
            case "numeric":
                pass
            case _:
                assert_never(literal.type)
        text = literal.text
        if re.fullmatch(r"-?[0-9]+", text):
            if -(2**31) <= int(text) < 2**31:
                return named_typing("INT", self.dialect)
            if -(2**63) <= int(text) < 2**63:
                return named_typing("BIGINT", self.dialect)
            kind = "decimal"
        else:
            kind = "exponent" if "e" in text.lower() else "decimal"
        if sum(character.isdigit() for character in text.split("e")[0].split("E")[0]) > EXACT_LITERAL_DIGITS:
            return None
        name = dict(self.semantics.literal_types).get(kind)
        if name is None:
            return None
        if exp.DataType.build(name, dialect=self.dialect).this in FLOATS:
            return named_typing(name, self.dialect)
        # An exact number is compared by value. A literal is one value, so its
        # scale (PostgreSQL's NUMERIC keeps the one written) does not matter.
        return ir.ValueTyping("DECIMAL LITERAL", False, True, True, casts=cast_table(self.semantics))

    def _constant(self: IrParser, origin: Origin, value: ir.LiteralValue | None) -> ir.Constant:
        return ir.Constant(origin=origin, value=value, typing=self._literal_typing(value))

    def _declared_type(self: IrParser, expression: ir.ScalarExpr, *, through_sets: bool = True) -> exp.DataType | None:
        """The type a CREATE TABLE declares for the column `expression` reads,
        through every column that passes it on. A set operation passes on its
        left input's type, which hazard checks want; `through_sets=False`
        stops there instead, for a rewrite that the right input's values must
        also satisfy. Each column walked keeps the answer, so a chain of
        views is walked once, not once per view reading it."""
        walked: list[tuple[ir.OutputColumn, bool]] = []
        kind: exp.DataType | None = None
        while isinstance(expression, ir.ColumnRef):
            column = expression.column
            if (column, through_sets) in self._passed_types:
                kind = self._passed_types[column, through_sets]
                break
            walked.append((column, through_sets))
            if not through_sets and column in self._set_outputs:
                break
            if column in self._declared_types:
                kind = self._declared_types[column]
                break
            expression = column.scalar_expr
        self._passed_types.update(dict.fromkeys(walked, kind))
        return kind


@cache
def named_typing(name: str, dialect: str) -> ir.ValueTyping | None:
    """How a value of the type `name` compares in `dialect` (`declared_typing`), worked out once."""
    return declared_typing(exp.DataType.build(name, dialect=dialect), dialect)
