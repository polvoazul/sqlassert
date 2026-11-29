"""Why an Enumerated Domain or an exhaustive CASE is not proved: where the
column stops being enumerated, or which source admits a value not listed.

Two ways to fail. A domain that is not known: the walk reads `_domain`'s
evidence down to the leaves that know none (a table column with no CHECK or
ENUM, an expression whose values are not enumerated, a relation sqlassert does
not model). A value not listed: one Cause, the values the marker misses,
each with the sources that admit it (a literal, a CHECK, a DECLARE ENUM).
"""

from __future__ import annotations

from collections.abc import Iterator

from sqlassert import ir
from sqlassert import properties as props
from sqlassert.diagnostics import quoted
from sqlassert.python_engine import Result, current_arena
from sqlassert.reporting import Step
from sqlassert.rules.causes.nulls import reading_alias
from sqlassert.rules.causes.unique import _Place, asserted_place, brief
from sqlassert.rules.domain import _domain, _expression_domain, _listed, _operand_name, _render


def explain_domain(property: props.EnumeratedDomain | props.ExhaustiveCase) -> Step | None:
    program = current_arena().program
    match property:
        case props.EnumeratedDomain(column=column, values=values):
            domain = _domain(column)
            relation = program.relation_of(frozenset({column}))
            place = asserted_place(relation) if relation is not None else _Place(column.name)
            name, listed, lister, anchor = quoted(column.name), values, "the ENUM", column
        case props.ExhaustiveCase(case=case):
            domain = _expression_domain(case.operand)
            place = _Place(brief(case.origin.detail), case.origin if case.origin.span else None)
            name, listed, lister = _operand_name(case.operand), _listed(case), "no WHEN arm"
            anchor = case.operand.column if isinstance(case.operand, ir.ColumnRef) else None
    if domain.value is None:
        shown: dict[tuple[str, str | None], Step] = {}
        for leaf in _unenumerated(domain):
            step = _cause(leaf, anchor, place)
            shown.setdefault((step.text, step.code), step)
        steps = tuple(shown.values())
        top = Step(f"{place.subject}: no finite domain is known for {name}", False, None, steps=steps)
        return top if top.causes() else None
    missing = sorted(domain.value - listed, key=lambda value: (value.type, value.text))
    if not missing:
        return None
    details = tuple(
        f"{value.sql()} comes from {'; '.join(dict.fromkeys(_source(leaf, value) for leaf in _admitting(domain, value)))}"
        for value in missing
    )
    verb = "does not list" if lister == "the ENUM" else "lists"
    cause = Step(f"{name} may be {_render(frozenset(missing))}, which {lister} {verb}", False, place.origin, "sql", "unlisted-value",
                 (*details, f"list {'it' if len(missing) == 1 else 'them'}, or keep {'it' if len(missing) == 1 else 'them'} out where the values come from"))
    return Step(f"{place.subject}: {name} may take a value not listed", False, None, steps=(cause,))


def _unenumerated(result: Result, seen: set[int] | None = None) -> Iterator[Result]:
    """The leaves of domain evidence that know no domain."""
    seen = set() if seen is None else seen
    if id(result) in seen or result.value is not None:
        return
    seen.add(id(result))
    children = [premise for premise in result.premises if premise.value is None]
    if not children:
        yield result
        return
    for child in children:
        yield from _unenumerated(child, seen)


def _admitting(result: Result, value: ir.LiteralValue, seen: set[int] | None = None) -> Iterator[Result]:
    """The leaves of domain evidence whose values include `value`."""
    seen = set() if seen is None else seen
    if id(result) in seen or not isinstance(result.value, frozenset) or value not in result.value:
        return
    seen.add(id(result))
    children = [premise for premise in result.premises if isinstance(premise.value, frozenset) and value in premise.value]
    if not children or "is known to be one of" in result.reason:
        yield result
        return
    for child in children:
        yield from _admitting(child, value, seen)


def _source(leaf: Result, value: ir.LiteralValue) -> str:
    """Where a value enters a domain."""
    subject = next((subject for subject in leaf.subjects if isinstance(subject, ir.Node)), None)
    if isinstance(subject, ir.Constant):
        return f"the literal {value.sql()}" + (f" (line {subject.origin.line})" if subject.origin.line else "")
    if isinstance(subject, ir.OutputColumn) and "is known to be one of" in leaf.reason:
        if _declared(leaf):
            return f"the DECLARE ENUM on {quoted(subject.name)}"
        owner = current_arena().program.column_to_parent_relation_index.get(subject)
        where = f" in {owner.name}" if isinstance(owner, ir.NamedRelation | ir.Alias) else ""
        return f"the CHECK on {quoted(subject.name)}{where}"
    return leaf.reason[0].lower() + leaf.reason[1:]


def _declared(result: Result) -> bool:
    """Whether evidence rests on a Property Declaration rather than Schema Knowledge."""
    return result.reason.startswith("Declared ") or any(_declared(premise) for premise in result.premises)


def _cause(leaf: Result, anchor: ir.OutputColumn | None, place: _Place) -> Step:
    subject = next((subject for subject in leaf.subjects if isinstance(subject, ir.Node)), None)
    if isinstance(subject, ir.OutputColumn) and leaf.reason.endswith("is not enumerated"):
        owner = current_arena().program.column_to_parent_relation_index.get(subject)
        if isinstance(owner, ir.OpaqueRelation):
            return Step(f"{quoted(subject.name)} comes from a relation sqlassert does not model", False, place.origin, "sqlassert", "not-modelled")
        reader = reading_alias(anchor, subject) if anchor is not None else None
        read = _Place(brief(reader.origin.detail), reader.origin) if reader is not None else place
        table = owner.name if isinstance(owner, ir.NamedRelation) else "its table"
        return Step(f"{read.subject}: {quoted(subject.name)} is not enumerated", False, read.origin, "declare", "not-enumerated",
                    (f"a CHECK ({subject.name} IN (...)) in {table}, or DECLARE ENUM({subject.name} IN (...)), states its values",))
    if isinstance(subject, ir.ScalarExpr) and leaf.reason == "Values of this expression are not enumerated":
        written = brief(subject.origin.detail)
        if isinstance(subject, ir.OpaqueExpression) or isinstance(subject, ir.Call) and not subject.function.modelled:
            return Step(f"{written}: sqlassert does not model its values", False, place.origin, "sqlassert", "not-modelled")
        return Step(f"{written}: its values are not enumerated", False, place.origin, "sql", "computed-value",
                    ("only literals, coalesce and CASE of enumerated values, and enumerated columns enumerate a value",))
    return Step(leaf.reason, False, place.origin, "sqlassert", "not-modelled")
