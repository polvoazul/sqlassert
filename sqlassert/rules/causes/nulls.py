"""Why a column may be NULL, or hold a NULL element: its Null Sources, each
a Cause where it is written.

The walk reads the evidence `_null_sources` (and `_column_elements`) left,
down to the leaves that are not proved: a join that pads the column, a
nullable table column (named by the FROM item that reads it), a NULL literal,
a CASE with no ELSE, an aggregate over no rows, or an expression or relation
sqlassert does not model. Proved branches (a source a condition removed) are
not followed.
"""

from __future__ import annotations

from collections.abc import Iterator

from sqlassert import ir
from sqlassert.diagnostics import quoted
from sqlassert.python_engine import Result, current_arena
from sqlassert.reporting import Step
from sqlassert.rules.causes.unique import _Place, alias_place, asserted_place, brief, deduped
from sqlassert.rules.nullability import _column_elements, _null_sources, non_null_column


def explain_non_null(columns: frozenset[ir.OutputColumn]) -> Step | None:
    program = current_arena().program
    relation = program.relation_of(columns)
    if relation is None:
        return None
    place = asserted_place(relation)
    steps = null_causes(columns, place)
    ordered = [column for column in relation.output_columns if column in columns and not non_null_column(column).value]
    top = Step(f"{place.subject}: {', '.join(quoted(column.name) for column in ordered)} may be NULL", False, None, steps=steps)
    return top if top.causes() else None


def explain_elements(columns: frozenset[ir.OutputColumn]) -> Step | None:
    program = current_arena().program
    relation = program.relation_of(columns)
    if relation is None:
        return None
    place = asserted_place(relation)
    steps: list[Step] = []
    for column in relation.output_columns:
        if column in columns and not (elements := _column_elements(column)).value:
            steps.extend(deduped(_cause(leaf, alias, column, place, elements=True) for leaf, alias in _leaves(elements)))
    top = Step(f"{place.subject}: an element may be NULL", False, None, steps=tuple(steps))
    return top if top.causes() else None


def null_causes(columns: frozenset[ir.OutputColumn], place: _Place) -> tuple[Step, ...]:
    """A Cause for each Null Source of each column that may be NULL."""
    relation = current_arena().program.relation_of(columns)
    ordered = [column for column in relation.output_columns if column in columns] if relation is not None else sorted(columns, key=lambda column: column.name)
    steps: list[Step] = []
    for column in ordered:
        if non_null_column(column).value:
            continue
        steps.extend(deduped(_cause(leaf, alias, column, place) for leaf, alias in _leaves(_null_sources(column))))
    return tuple(steps)


def _leaves(result: Result, alias: ir.Alias | None = None, seen: set[int] | None = None) -> Iterator[tuple[Result, ir.Alias | None]]:
    """The unproved leaves of Null Source evidence, each with the nearest
    Alias the walk passed through on the way to it."""
    seen = set() if seen is None else seen
    if id(result) in seen or result.value is True or (isinstance(result.value, frozenset) and not result.value):
        return
    seen.add(id(result))
    program = current_arena().program
    for subject in result.subjects:
        if isinstance(subject, ir.OutputColumn) and isinstance(owner := program.column_to_parent_relation_index.get(subject), ir.Alias):
            alias = owner
    if result.reason.startswith("With no ELSE"):
        yield result, alias
        return
    children = list(result.members.values()) if result.members else result.premises
    if not children:
        if result.value is False:
            yield result, alias
        return
    for child in children:
        yield from _leaves(child, alias, seen)


def _cause(leaf: Result, alias: ir.Alias | None, column: ir.OutputColumn, place: _Place, *, elements: bool = False) -> Step:
    """A Cause for one unproved leaf of `column`'s evidence."""
    name = quoted(column.name)
    subjects = leaf.subjects
    join = next((subject for subject in subjects if isinstance(subject, ir.Join)), None)
    table = next((subject for subject in subjects if isinstance(subject, ir.NamedRelation)), None)
    if join is not None and "padded" in leaf.reason:
        return Step(f"{brief(join.origin.detail)} pads {name}", False, join.origin, "sql", "padded",
                    ("on rows it does not match; an INNER JOIN, or a WHERE that rejects NULL there, removes the padding",))
    if table is not None and (source := next((subject for subject in subjects if isinstance(subject, ir.OutputColumn)), None)) is not None:
        alias = reading_alias(column, source) or alias

    def read() -> _Place:
        """Where `column` is read. Only the Causes that name it render its SQL: an Alias's may be a whole query."""
        return alias_place(alias) if alias is not None else place

    if table is not None and table.role is ir.RelationRole.TABLE and not table.is_schema_complete:
        where = read()
        return Step(f"{where.subject}: no CREATE TABLE declares it, so whether {name} may be NULL is unknown", False, where.origin,
                    "declare", "undeclared-table", ("declare it with CREATE TABLE, or analyze with a database connection",))
    if table is not None and "is nullable in" in leaf.reason:
        source = next((subject for subject in subjects if isinstance(subject, ir.OutputColumn)), column)
        where = read()
        return Step(f"{where.subject}: {quoted(source.name)} is nullable", False, where.origin, "declare", "nullable-column",
                    (f"declare it NOT NULL in {table.name} if it holds",))
    if elements and "DECLARE NOT NULL ELEMENTS" in leaf.reason:
        where = read()
        return Step(f"{where.subject}: {name} may hold a NULL element", False, where.origin, "declare", "nullable-elements",
                    (f"DECLARE NOT NULL ELEMENTS({column.name}) states it does not",))
    expression = next((subject for subject in subjects if isinstance(subject, ir.ScalarExpr)), None)
    written = f" ({brief(expression.origin.detail)})" if expression is not None else ""
    if leaf.reason.startswith("With no ELSE"):
        return Step(f"{name}: a CASE with no ELSE is NULL where no WHEN matches{written}", False, place.origin, "sql", "case-without-else",
                    ("an ELSE, or a WHEN for every value of the operand's domain, removes it",))
    if leaf.reason == "A NULL literal is null":
        return Step(f"{name} is NULL where it takes a NULL literal", False, place.origin, "sql", "null-literal")
    if "grouped by nothing" in leaf.reason:
        return Step(f"{name}: {leaf.reason}{written}", False, place.origin, "sql", "empty-aggregate")
    return Step(f"{name}: {leaf.reason}{written}", False, place.origin, "sqlassert", "not-modelled")


def read_place(column: ir.OutputColumn, source: ir.OutputColumn, place: _Place) -> _Place:
    """Where `column` reads the table column `source`: the Alias that reads it
    (`reading_alias`), else `place`."""
    reader = reading_alias(column, source)
    return alias_place(reader) if reader is not None else place


def reading_alias(column: ir.OutputColumn, source: ir.OutputColumn) -> ir.Alias | None:
    """The Alias through which `column`'s value reads the table column
    `source`: following the columns it is computed from, and a set
    operation's inputs, down to the first Alias column that reads `source`."""
    program = current_arena().program
    pending, seen = [column], set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        owner = program.column_to_parent_relation_index.get(current)
        if isinstance(owner, ir.Alias) and isinstance(current.scalar_expr, ir.ColumnRef) and current.scalar_expr.column is source:
            return owner
        if isinstance(owner, ir.SetOperation) and (arms := owner.arms(current)) is not None:
            pending.extend(arms)
        pending.extend(_references(current.scalar_expr))
    return None


def _references(expression: ir.ScalarExpr) -> Iterator[ir.OutputColumn]:
    """Every column `expression` reads."""
    pending: list[ir.Node] = [expression]
    while pending:
        node = pending.pop()
        if isinstance(node, ir.ColumnRef):
            yield node.column
        pending.extend(child for child in ir.children(node) if isinstance(child, ir.ScalarExpr))

