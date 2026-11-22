"""Structural properties over the relational IR."""

from __future__ import annotations

from typing import dataclass_transform

from sqlassert.ir.model import Join, LiteralValue, NodeMeta, OutputColumn, SimpleCase


@dataclass_transform(eq_default=True, frozen_default=True, kw_only_default=True)
class PropertyMeta(NodeMeta):
    """Make every Property a value: two claims of the same class over the
    same subjects are one claim (ADR 0002). Its fields hold IR nodes, which
    keep their identity, so equal claims are about the same occurrences."""

    value_equality = True


class Property(metaclass=PropertyMeta, abstract=True):
    """One semantic statement, independent of how it enters reasoning."""


class NonNullColumn(Property):
    column: OutputColumn


class NonNullColumns(Property):
    """Every listed column is non-null: one assertion for a whole column list."""

    columns: frozenset[OutputColumn]


class NonNullElements(Property):
    """No listed column's value has a NULL element: an ARRAY's elements, a
    ROW's fields, a MAP's values, nested ones included (`NOT NULL ELEMENTS`).
    Says nothing of the value itself, which may be NULL. No catalog states it,
    so it is only asserted or declared."""

    columns: frozenset[OutputColumn]


class UniqueSet(Property):
    columns: frozenset[OutputColumn]


class NonNullUniqueSet(UniqueSet):
    """A Unique Set whose columns are all non-null."""


class FunctionalDependency(Property):
    """Rows agreeing on every `determinant` column, all non-null, agree on
    every `dependent` column (`DETERMINES`). Lax: NULL in the determinant
    exempts a row, as it does for a Unique Set."""

    determinant: frozenset[OutputColumn]
    dependent: frozenset[OutputColumn]


class EnumeratedDomain(Property):
    """Every non-null value of `column` is one of `values`.

    NULL is outside every domain (`NOT NULL` governs it), and a domain does
    not claim that each of its values occurs.
    """

    column: OutputColumn
    values: frozenset[LiteralValue]


class ExhaustiveCase(Property):
    """Every member of `case`'s operand's Enumerated Domain has a WHEN arm
    that is exactly that literal, so no non-null operand value reaches ELSE.

    ELSE never substitutes for an arm, and a NULL operand, which matches no
    arm, is left to `NOT NULL`.
    """

    case: SimpleCase


class ManyToOneJoin(Property):
    """A join that cannot repeat a row of its left input: each left row
    matches at most one right row (`MANY TO ONE`)."""

    join: Join


class OneToManyJoin(Property):
    """A join that cannot repeat a row of its right input: each right row
    matches at most one left row (`ONE TO MANY`)."""

    join: Join


class OneToOneJoin(Property):
    """A join that repeats a row of neither input (`ONE TO ONE`)."""

    join: Join


class UniqueJoin(Property):
    """A join that repeats rows of at most one input: it is not many to many
    (`UNIQUE`, `NOT MANY TO MANY`)."""

    join: Join


class ExactlyOneJoin(Property):
    """A join in which every row of its left input matches exactly one right row.

    The join neither multiplies nor removes left rows, and a left join
    null-extends none of them.
    """

    join: Join


class ReferentialCoverage(Property):
    """Every row whose referencing columns are all non-null has a row of the
    referenced relation equal to it on the paired referenced columns.

    Columns pair by position. A row with a null referencing component is exempt
    (`MATCH SIMPLE`). This is the part of a Foreign Key that Knowledge supplies:
    `REFERENCES` constraints, catalog foreign keys, and declarations.
    """

    columns: tuple[OutputColumn, ...]
    referenced_columns: tuple[OutputColumn, ...]


class ForeignKey(ReferentialCoverage):
    """Referential Coverage onto a Unique Set of the referenced relation."""
