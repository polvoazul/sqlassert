"""Why Referential Coverage (and so a Foreign Key) is not proved: where the
referencing columns lose it on the way down to a table.

The walk reads the evidence `referential_coverage` left, down to the leaves
that are not proved: a table with no Foreign Key from those columns (named by
the FROM item that reads them), a relation that may drop the referenced rows,
a column that is not passed through from one input row, a relation sqlassert
does not model. The referenced side of a Foreign Key must be a Unique Set:
the Unique Set walk says why it is not.
"""

from __future__ import annotations

from collections.abc import Iterator

from sqlassert import ir
from sqlassert import properties as props
from sqlassert.diagnostics import quoted
from sqlassert.python_engine import Result, current_arena
from sqlassert.reporting import Step
from sqlassert.rules.causes.nulls import reading_alias
from sqlassert.rules.causes.unique import _Place, asserted_place, brief, explain_unique_set, names
from sqlassert.rules.foreign_key import _describe, referential_coverage
from sqlassert.rules.uniqueness import unique_set


def explain_coverage(property: props.ReferentialCoverage) -> Step | None:
    program = current_arena().program
    relation = program.relation_of(frozenset(property.columns))
    if relation is None:
        return None
    place = asserted_place(relation)
    steps = list(coverage_causes(referential_coverage(property.columns, property.referenced_columns), property.columns, place))
    if isinstance(property, props.ForeignKey) and not unique_set(frozenset(property.referenced_columns)).value:
        referenced = explain_unique_set(frozenset(property.referenced_columns), non_null=False)
        steps.append(Step(f"the referenced columns {_describe(property.referenced_columns)} are not a Unique Set", False, None,
                          steps=referenced.steps if referenced is not None else ()))
    top = Step(f"{place.subject}: {names(property.columns)} is not proved to reference {_describe(property.referenced_columns)}", False, None, steps=tuple(steps))
    return top if top.causes() else None


def at_least_one(join: ir.Join) -> tuple[Step, ...]:
    """Why an Exactly One Join's left rows may match no right row."""
    from sqlassert.rules.exactly_one import _cross_equalities, _has_a_row, _is_true

    subject = brief(join.origin.detail)
    if all(_is_true(conjunct) for conjunct in join.conjuncts):
        if _has_a_row(join.right).value:
            return ()
        return (Step(f"{subject}: its right input may have no rows", False, join.origin, "sql", "empty-input"),)
    pairs, others = _cross_equalities(join)
    if not pairs:
        return (Step(f"{subject}: at least one match needs an equality between a left and a right column", False, join.origin, "sql", "no-equality"),)
    lefts = tuple(left for left, _ in pairs)
    rights = tuple(right for _, right in pairs)
    steps = list(coverage_causes(referential_coverage(lefts, rights), lefts, _Place(subject, join.origin)))
    steps.extend(
        Step(f"{brief(conjunct.origin.detail)}: only column-to-column equalities between the inputs are known to keep a covering row",
             False, join.origin, "sqlassert", "other-conjunct")
        for conjunct in others
    )
    if not steps:
        return ()
    return (Step(f"{subject}: a left row may match no right row", False, None, steps=tuple(steps)),)


def coverage_causes(evidence: Result[bool], columns: tuple[ir.OutputColumn, ...], place: _Place) -> tuple[Step, ...]:
    """A Cause for each unproved leaf of coverage evidence for `columns`."""
    if evidence.value:
        return ()
    shown: dict[tuple[str, str | None], Step] = {}
    for leaf in _leaves(evidence):
        step = _cause(leaf, columns, place)
        shown.setdefault((step.text, step.code), step)
    return tuple(shown.values())


def _leaves(result: Result, seen: set[int] | None = None) -> Iterator[Result]:
    seen = set() if seen is None else seen
    if id(result) in seen or result.value is not False:
        return
    seen.add(id(result))
    if not result.premises:
        yield result
        return
    for premise in result.premises:
        yield from _leaves(premise, seen)


def _cause(leaf: Result, columns: tuple[ir.OutputColumn, ...], place: _Place) -> Step:
    reason = leaf.reason
    relation = next((subject for subject in leaf.subjects if isinstance(subject, ir.RelationExpr)), None)
    at = relation.origin if relation is not None and relation.origin.span is not None else place.origin
    if reason.startswith("No known Foreign Key"):
        source = next((subject for subject in leaf.subjects if isinstance(subject, ir.OutputColumn)), None)
        reader = reading_alias(columns[0], source) if source is not None else None
        read = _Place(brief(reader.origin.detail), reader.origin) if reader is not None else place
        return Step(f"{read.subject}: {reason[0].lower()}{reason[1:]}", False, read.origin, "declare", "no-foreign-key",
                    ("declare it with REFERENCES or DECLARE FOREIGN KEY if it holds",))
    if "may drop rows of its input" in reason and relation is not None:
        return Step(f"{brief(relation.origin.detail)} may drop referenced rows", False, at, "sql", "narrowed-reference",
                    ("coverage of its input does not carry over: a row it drops may be the one a referencing row needs",))
    if "are not passed through" in reason:
        computed = [subject for subject in leaf.subjects if isinstance(subject, ir.OutputColumn) and not isinstance(subject.scalar_expr, ir.ColumnRef)]
        if computed:
            written = ", ".join(f"{quoted(column.name)} = {brief(column.origin.detail.rsplit(' AS ', 1)[0])}" for column in computed)
            return Step(f"{written} is computed, so no Foreign Key carries over to it", False, at, "sql", "not-passed-through")
        return Step(reason, False, at, "sql", "not-passed-through")
    if "unanalyzed relation" in reason or "not paired by position" in reason:
        return Step(reason, False, at, "sqlassert", "not-modelled")
    if "no complete declared schema" in reason:
        return Step(reason, False, at, "declare", "undeclared-table")
    return Step(reason, False, at, "sql", "coverage")
