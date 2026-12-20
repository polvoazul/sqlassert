"""Functional dependencies, their closure, and the Unique Sets closure proves.

Every relation has a Row Identity that tells its rows apart. A key is a
functional dependency onto it, an equality is a pair of dependencies, and a
constant is a dependency from the empty set, so one question decides
uniqueness: does the closure of a column set reach the Row Identity?

`_functional_dependencies(relation)` holds only the dependencies a relation
introduces itself, over its own output columns and Row Identities. The
dependencies of its inputs are not copied up: `_closure` maps the columns it
has reached into each input, takes the input's closure there, and maps the
result back. Columns an operation drops therefore still take part ("hide,
don't delete"), and each Alias reasons about its own rows even when two
Aliases share one Named Relation.

A strict dependency holds on every pair of rows, NULL agreeing with NULL; a
lax one only where its determinant is non-null. Closure steps through a lax
dependency only when every determinant column is definite: requested as
non-null by the caller, or proved non-null.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from itertools import combinations, product
from math import comb
from typing import assert_never

from sqlassert.diagnostics import quoted
from sqlassert import ir
from sqlassert.properties import FunctionalDependency, NonNullUniqueSet, Property, UniqueSet
from sqlassert.python_engine import Result, Stratum, all_of, analysis, any_of, cache, current_arena, unknown
from sqlassert.rules.column_set import Attribute, Closure, RowIdentity
from sqlassert.rules.equality import _constant_value, _equal_columns, _predicate_constants, _predicate_equalities, _same_set_types, _typed_arms
from sqlassert.rules.value_typing import (
    _binary_text, _boolean, _identity_comparison, _signed_integer, exact_comparison, fixes, reflected_column, reflected_operand, respected_inputs,
    respects_equality, scalar_typing,
)
from sqlassert.rules.nullability import Padding, _null_sources, _padded_sides, non_null_column, non_null_columns


@dataclass(frozen=True)
class Dependency:
    """`determinant → dependent`; an empty determinant makes the dependent constant."""

    determinant: frozenset[Attribute]
    dependent: Attribute
    strict: bool


type Dependencies = dict[Dependency, Result[bool]]


# Public analyses ---------------------------------------------------------------


@analysis(Stratum.UNIQUE_SET, evaluates=UniqueSet)
def unique_set(columns: frozenset[ir.OutputColumn]) -> Result[bool]:
    relation = current_arena().program.relation_of(columns)
    if relation is None:
        return unknown("A unique set must have columns belonging to one relation", *columns)
    return _reaches_row_identity(_closure(relation, frozenset(columns), frozenset(columns)))


@analysis(Stratum.UNIQUE_SET, evaluates=NonNullUniqueSet)
def non_null_unique_set(columns: frozenset[ir.OutputColumn]) -> Result[bool]:
    return unique_set(columns) & non_null_columns(columns)


@analysis(Stratum.CLOSURE, evaluates=FunctionalDependency)
def functional_dependency(determinant: frozenset[ir.OutputColumn], dependent: frozenset[ir.OutputColumn]) -> Result[bool]:
    relation = current_arena().program.relation_of(determinant | dependent)
    if relation is None:
        return unknown("A functional dependency must have columns belonging to one relation", *determinant, *dependent)
    closure = _closure(relation, frozenset(determinant), frozenset(determinant))
    ordered = [column for column in relation.output_columns if column in dependent]
    return all_of(
        closure.members[column] if column in closure.value.columns
        else unknown(f"{quoted(column.name)} is not determined", column)
        for column in ordered
    )


def _reaches_row_identity(closure: Result[Closure]) -> Result[bool]:
    identity = RowIdentity(closure.value.relation)
    if identity in closure.value.columns:
        return Result(True, "The columns determine the row", (closure.value.relation,), [closure.members[identity]])
    gaps = _uncovered_keys(closure)
    if not gaps:
        return unknown("No known unique set on this relation", closure.value.relation)
    return any_of(gaps)


@dataclass(frozen=True)
class KeyGap:
    """A known key a closure misses: the key's `reached` attributes and its
    `missing` columns, with the evidence of the key."""

    reached: frozenset[Attribute]
    missing: tuple[ir.OutputColumn, ...]
    evidence: Result[bool]


def _key_gaps(closure: Result[Closure]) -> list[KeyGap]:
    """Each known key the closure misses, down through every input the
    closure looked into."""
    relation = closure.value.relation
    identity = RowIdentity(relation)
    gaps: list[KeyGap] = []
    for dependency, evidence in _functional_dependencies(relation).value.items():
        if dependency.dependent != identity or dependency.determinant <= closure.value.columns:
            continue
        missing = tuple(column for column in relation.output_columns if column in dependency.determinant - closure.value.columns)
        gaps.append(KeyGap(dependency.determinant & closure.value.columns, missing, evidence))
    for premise in closure.value.inputs:
        if RowIdentity(premise.value.relation) not in premise.value.columns:
            gaps.extend(_key_gaps(premise))
    return gaps


def _uncovered_keys(closure: Result[Closure]) -> list[Result[bool]]:
    """Each known key the closure misses, naming its missing columns."""
    return [gap.evidence & unknown("Unique-set columns are not covered", *gap.missing) for gap in _key_gaps(closure)]


# Closure -----------------------------------------------------------------------


@analysis(Stratum.CLOSURE)
def _closure(relation: ir.RelationExpr, columns: frozenset[Attribute], definite: frozenset[Attribute]) -> Result[Closure]:
    """Every attribute of `relation` that `columns` determine, on the pairs of
    rows where every `definite` attribute is non-null.

    Counter-based (Paulley's FD-graph closure): a dependency fires once all of
    its determinant is reached. Each reached attribute's member cites the
    dependency or input that reached it.
    """
    reached: dict[Attribute, Result[bool]] = {}
    queue: list[Attribute] = []

    def reach(attribute: Attribute, evidence: Result[bool]) -> None:
        if attribute in reached:
            reached[attribute] = reached[attribute] | evidence
            return
        reached[attribute] = evidence
        queue.append(attribute)

    is_definite = _definiteness(relation, definite)
    dependencies = _functional_dependencies(relation)
    constants, uses = _dependency_index(relation)
    # Determinant attributes not yet reached, counted on first use.
    waiting: dict[Dependency, int] = {}

    def fire(dependency: Dependency) -> None:
        if not dependency.strict and not all(is_definite(attribute) for attribute in dependency.determinant):
            return  # Lax steps need non-null middles (Paulley fd7b).
        premises = [dependencies.value[dependency], *(reached[attribute] for attribute in dependency.determinant)]
        reach(dependency.dependent, Result(True, "Functional dependency", (relation, dependency.dependent), premises))

    for column in columns:
        reach(column, Result(True, "In the requested set", (column,)))
    for dependency in constants:
        fire(dependency)
    inputs: dict[int, Result[Closure]] = {}
    while True:
        while queue:
            attribute = queue.pop()
            if attribute == RowIdentity(relation):
                for column in _row_attributes(relation):
                    reach(column, Result(True, "The row identity determines every column", (relation,), [reached[attribute]]))
            for dependency in uses.get(attribute, ()):
                count = waiting[dependency] = waiting.get(dependency, len(dependency.determinant)) - 1
                if count == 0:
                    fire(dependency)
        for index, delegation in enumerate(_delegations(relation)):
            closure = delegation.run(reached, is_definite)
            if closure is None:
                continue
            inputs[index] = closure
            # The one-to-one calls that carried reached columns down.
            carried = [proof for attribute, proof in delegation.through.items() if attribute in reached]
            for source, attributes in delegation.back.items():
                for attribute in attributes if source in closure.value.columns else ():
                    if attribute not in reached:
                        reach(attribute, Result(True, delegation.reason, (relation, attribute), [closure.members[source], *carried]))
            for attribute, sources in delegation.computed.items():
                if sources <= closure.value.columns and attribute not in reached:
                    reason = "A deterministic function of determined input columns"
                    reach(attribute, Result(True, reason, (relation, attribute), [closure.members[source] for source in sources]))
        if isinstance(relation, ir.SetOperation) and relation.operator == "union":
            for attribute, proof in _union_closure(relation, reached, is_definite):
                if attribute not in reached:
                    reach(attribute, proof)
        if not queue:
            break
    value = Closure(relation, set(reached), tuple(inputs.values()))
    return Result(value, "Closure", (relation,), list(inputs.values()), members=reached)


def _definiteness(relation: ir.RelationExpr, definite: frozenset[Attribute]) -> Callable[[Attribute], bool]:
    """Whether an attribute is non-null on the pairs of rows a closure of
    `relation` compares: requested so, non-null on every row, or NULL only
    where a `definite` one is."""
    known: dict[Attribute, bool] = {}

    def is_definite(attribute: Attribute) -> bool:
        if attribute not in known:
            known[attribute] = attribute in definite or _definite(relation, attribute) or _padded_with(relation, attribute, definite)
        return known[attribute]

    return is_definite


def _mapped_closure(
    relation: ir.RelationExpr, mapped: Iterable[tuple[Attribute, Attribute]], is_definite: Callable[[Attribute], bool]
) -> Result[Closure]:
    """The closure in `relation` of the attributes each `(own, upstream)` pair
    maps into it, `upstream` definite where `own` is."""
    pairs = list(mapped)
    return _closure(relation, frozenset(upstream for _, upstream in pairs), frozenset(upstream for own, upstream in pairs if is_definite(own)))


@cache
def _dependency_index(relation: ir.RelationExpr) -> tuple[tuple[Dependency, ...], dict[Attribute, tuple[Dependency, ...]]]:
    """`relation`'s dependencies with an empty determinant, and those using
    each attribute, in `_functional_dependencies` order."""
    constants: list[Dependency] = []
    uses: dict[Attribute, list[Dependency]] = {}
    for dependency in _functional_dependencies(relation).value:
        if not dependency.determinant:
            constants.append(dependency)
        for attribute in dependency.determinant:
            uses.setdefault(attribute, []).append(dependency)
    return tuple(constants), {attribute: tuple(dependencies) for attribute, dependencies in uses.items()}


def _union_closure(
    relation: ir.SetOperation, reached: dict[Attribute, Result[bool]], is_definite: Callable[[Attribute], bool]
) -> Iterator[tuple[Attribute, Result[bool]]]:
    """What a UNION's reached columns determine across its inputs."""
    yield from _separated_inputs(relation, reached, is_definite)
    yield from _shared_table_rows(relation, reached, is_definite)


def _separated_inputs(
    relation: ir.SetOperation, reached: dict[Attribute, Result[bool]], is_definite: Callable[[Attribute], bool]
) -> Iterator[tuple[Attribute, Result[bool]]]:
    """A reached tag, constant and different in each input, keeps rows of one
    input from agreeing with rows of the other; within each input, its own
    closure decides. Both input closures start from every reached column,
    whichever tag separates, so the first such tag suffices."""
    arms = _union_arms(relation)
    for tag in arms:
        if tag not in reached or (constants := _tag_constants(arms[tag])) is None:
            continue
        closures = _union_input_closures(relation, arms, reached, is_definite)
        for attribute, (a, b) in [*arms.items(), (RowIdentity(relation), (RowIdentity(relation.left), RowIdentity(relation.right)))]:
            if a in closures[0].members and b in closures[1].members:
                yield attribute, Result(True, "The determinant separates the UNION inputs and determines the value in both",
                                        (relation, tag), [*constants, reached[tag], closures[0].members[a], closures[1].members[b]])
        return


def _union_arms(relation: ir.SetOperation) -> dict[ir.OutputColumn, tuple[ir.OutputColumn, ir.OutputColumn]]:
    """Each UNION column whose inputs' columns compare alike, with them (`_typed_arms`)."""
    return {column: pair for column in relation.output_columns if (pair := _typed_arms(relation, column)) is not None}


def _union_input_closures(
    relation: ir.SetOperation, arms: dict[ir.OutputColumn, tuple[ir.OutputColumn, ir.OutputColumn]],
    reached: Iterable[Attribute], is_definite: Callable[[Attribute], bool],
) -> list[Result[Closure]]:
    """The closure in each UNION input of the reached columns' arms there."""
    return [
        _mapped_closure(source, ((column, arms[column][side]) for column in arms if column in reached), is_definite)
        for side, source in enumerate((relation.left, relation.right))
    ]


def _tag_constants(arms: tuple[ir.OutputColumn, ir.OutputColumn]) -> tuple[Result, Result] | None:
    """The constants of a UNION column's input columns, when they differ, so
    the column tells the inputs' rows apart; None otherwise."""
    first, second = (_constant_value(arm) for arm in arms)
    if first.value is None or second.value is None or not _distinct_tags(arms, first.value[0], second.value[0]):
        return None
    return first, second


# DOUBLE holds every integer of up to 15 digits exactly, so tags that short
# stay distinct whichever numeric type an engine gives the literal.
_EXACT_DIGITS = 15


def _distinct_tags(arms: tuple[ir.OutputColumn, ir.OutputColumn], first: ir.LiteralValue | None, second: ir.LiteralValue | None) -> bool:
    """Whether the constants `first` and `second` of a UNION's input columns
    `arms` never compare equal."""
    if first is None or second is None:
        return first != second
    if first.type == second.type == "string" and all(_binary_text(arm).value for arm in arms):
        return first != second
    if first.type == second.type == "boolean" and all(_boolean(arm) for arm in arms):
        return first != second
    if first.type == second.type == "numeric":
        return (
            all(_signed_integer(arm) or isinstance(arm.scalar_expr, ir.Constant) for arm in arms)
            and all(value.text.lstrip("-").isdigit() and len(value.text.lstrip("-")) <= _EXACT_DIGITS for value in (first, second))
            and int(first.text) != int(second.text)
        )
    return False


def _shared_table_rows(
    relation: ir.SetOperation, reached: dict[Attribute, Result[bool]], is_definite: Callable[[Attribute], bool]
) -> Iterator[tuple[Attribute, Result[bool]]]:
    """Both UNION inputs copying one table's columns along one path each: a
    key of that table among the reached columns picks one table row, from
    whichever input a row came, and that row fixes every column copied along
    the same paths. `SELECT empno, deptno FROM emp WHERE deptno = 10 UNION
    ALL SELECT empno, deptno FROM emp WHERE deptno = 20` keeps `empno ->
    deptno`."""
    paths: dict[tuple[tuple[ir.RelationExpr, ...], tuple[ir.RelationExpr, ...]], list[tuple[ir.OutputColumn, ir.OutputColumn]]] = {}
    for column in relation.output_columns:
        if (arms := _typed_arms(relation, column)) is None:
            continue
        left, right = (_table_column(arm) for arm in arms)
        if left is not None and right is not None and left[1] is right[1]:
            paths.setdefault((left[0], right[0]), []).append((column, left[1]))
    program = current_arena().program
    for members in paths.values():
        determinant = [(column, source) for column, source in members if column in reached and _identity_comparison(column).value]
        if not determinant:
            continue
        table = determinant[0][1].get_relation(program)
        closure = _mapped_closure(table, determinant, is_definite)
        if RowIdentity(table) not in closure.value.columns:
            continue
        proof = Result(True, "Both UNION inputs copy one row of the table, which the determinant picks", (relation, table),
                       [closure.members[RowIdentity(table)], *(reached[column] for column, _ in determinant)])
        for column, _ in members:
            yield column, proof


def _table_column(column: ir.OutputColumn) -> tuple[tuple[ir.RelationExpr, ...], ir.OutputColumn] | None:
    """The table column `column` copies and the relations it passes through,
    or None when it is computed, grouped away, or read from a set operation.

    Columns copied along one path carry one table row's values on each row:
    each relation on it keeps a row's columns together (a join side, a group's
    shared grouping values), and a padded row is NULL on all of them."""
    program = current_arena().program
    path: list[ir.RelationExpr] = []
    while True:
        relation = column.get_relation(program).closed
        path.append(relation)
        match relation:
            case ir.NamedRelation(role=ir.RelationRole.TABLE):
                return tuple(path), column
            case ir.Join(left=left, right=right) if left is right:
                return None  # Two rows of one relation, on one path.
            case ir.Aggregate(grouping_outputs=grouping) if column not in grouping:
                return None
            case ir.SetOperation() | ir.OpaqueRelation():
                return None
            case (
                ir.NamedRelation() | ir.Alias() | ir.Join() | ir.Filter() | ir.Project() | ir.Limit()
                | ir.Aggregate() | ir.Distinct() | ir.QualifyByPartition()
            ):
                pass
            case _:
                assert_never(relation)
        if not isinstance(column.scalar_expr, ir.ColumnRef):
            return None
        column = column.scalar_expr.column


def _row_attributes(relation: ir.RelationExpr) -> tuple[Attribute, ...]:
    match relation:
        case ir.Join(kind="semi" | "anti", left=left):
            return (*relation.output_columns, RowIdentity(left))
        case ir.Join(left=left, right=right):
            return (*relation.output_columns, RowIdentity(left), RowIdentity(right))
        case _:
            return relation.output_columns


@cache
def _definite(relation: ir.RelationExpr, attribute: Attribute) -> bool:
    """Whether `attribute` is non-null on every row of `relation`."""
    match attribute:
        case RowIdentity(relation=owner) if owner is relation:
            return True
        case RowIdentity(relation=side):
            # An input's identity at a join: NULL on the rows that pad its side.
            return isinstance(relation, ir.Join) and (side is relation.left) not in _padded_sides(relation)
        case ir.OutputColumn():
            return non_null_column(attribute).value


def _padded_with(relation: ir.RelationExpr, attribute: Attribute, definite: frozenset[Attribute]) -> bool:
    """Whether `attribute` is non-null wherever the `definite` columns are:
    its only null sources are paddings that make one of them NULL too. Past
    `d LEFT JOIN emp e ON d.deptno = e.deptno`, `e.deptno` is NULL only on
    padded rows (ON rejects NULL on the others), so it is non-null on every
    row where `e.empno` is."""
    if isinstance(attribute, RowIdentity) and isinstance(relation, ir.Join):
        return any(column in definite for column in _pass_through(relation, attribute.relation))
    if not isinstance(attribute, ir.OutputColumn) or not definite:
        return False
    sources = _null_sources(attribute).value
    return bool(sources) and sources <= _covered_paddings(definite)


@cache
def _covered_paddings(definite: frozenset[Attribute]) -> frozenset[Padding]:
    """The paddings that make one of the `definite` columns NULL."""
    return frozenset(
        source for column in definite if isinstance(column, ir.OutputColumn)
        for source in _null_sources(column).value if isinstance(source, Padding)
    )


@dataclass(frozen=True)
class _Delegation:
    """How rows of a relation map onto rows of one input, for taking closure there.

    `down` maps the relation's attributes to the input's; `back` maps input
    attributes reached there back up, each to every attribute carrying it
    (`SELECT deptno, deptno AS deptno2` passes one input column twice), and
    `computed` maps each of the relation's columns computed from input
    attributes to them: reaching all of them reaches it. `valid` says whether two rows agreeing on the reached
    attributes may be compared as input rows at all.
    """

    input: ir.RelationExpr
    down: dict[Attribute, Attribute]
    back: dict[Attribute, tuple[Attribute, ...]]
    reason: str
    valid: Callable[[dict[Attribute, Result[bool]], Callable[[Attribute], bool]], bool] | None = None
    computed: dict[Attribute, frozenset[Attribute]] = field(default_factory=dict)
    # Why each attribute `down` maps through a one-to-one call keeps rows apart.
    through: dict[Attribute, Result] = field(default_factory=dict)

    def run(self, reached: dict[Attribute, Result[bool]], is_definite: Callable[[Attribute], bool]) -> Result[Closure] | None:
        if self.valid is not None and not self.valid(reached, is_definite):
            return None
        return _mapped_closure(self.input, ((attribute, self.down[attribute]) for attribute in reached if attribute in self.down), is_definite)


@cache
def _delegations(relation: ir.RelationExpr) -> list[_Delegation]:
    """How `relation`'s rows map onto each input's: fixed per relation, so
    every closure about it walks the same maps."""
    relation = relation.closed
    match relation:
        case ir.Alias(source=source) | ir.NamedRelation(body=ir.RelationExpr() as source) | ir.Filter(input=source) | ir.Project(input=source) | ir.Limit(input=source) | ir.QualifyByPartition(input=source):
            return [_row_preserving(relation, source)]
        case ir.Join(kind="inner" | "cross" | "left" | "right" | "full"):
            return [_join_side(relation, True), _join_side(relation, False)]
        case ir.Join(kind="semi" | "anti", left=source):
            # Each output row is one left row.
            return [_row_preserving(relation, source)]
        case ir.Aggregate(input=source):
            grouped = _grouped(relation, source)
            return [grouped, *_picked(relation, grouped)]
        case ir.Distinct(input=source):
            return [_grouped(relation, source)]
        case ir.SetOperation(operator="intersect" | "except", left=source):
            # A cast in the set operation may collapse distinct input rows.
            if not _same_set_types(relation, relation.output_columns):
                return []
            delegations = [_grouped(relation, source)]
            if relation.operator == "intersect" and all(
                _identity_comparison(column).value for column in (*source.output_columns, *relation.right.output_columns)
            ):
                down: dict[Attribute, Attribute] = dict(zip(relation.output_columns, relation.right.output_columns))
                back = _inverse(down)
                back[RowIdentity(relation.right)] = (RowIdentity(relation),)
                delegations.append(_Delegation(relation.right, down, back, "Determined in the matching INTERSECT input"))
            return delegations
        case ir.Join() | ir.SetOperation() | ir.NamedRelation() | ir.OpaqueRelation():
            return []
        case _:
            assert_never(relation)


@cache
def _pass_through(relation: ir.RelationExpr, source: ir.RelationExpr) -> dict[ir.OutputColumn, ir.OutputColumn]:
    """Each output column that passes an input column through, with that column."""
    mapping: dict[ir.OutputColumn, ir.OutputColumn] = {}
    inputs = frozenset(source.output_columns)
    for column in relation.output_columns:
        match column.scalar_expr:
            case ir.ColumnRef(column=upstream) if upstream in inputs:
                mapping[column] = upstream
            case _:
                pass  # A computed column passes nothing through.
    return mapping


@cache
def _one_to_one(relation: ir.RelationExpr, source: ir.RelationExpr) -> dict[ir.OutputColumn, ir.OutputColumn]:
    """Each output column that is an input column, or a one-to-one function
    of one (`a + 1` over integers: `reflected_column`), with that column:
    equal on one, equal on the other."""
    passed = _pass_through(relation, source)
    mapping: dict[ir.OutputColumn, ir.OutputColumn] = {}
    inputs = frozenset(source.output_columns)
    for column in relation.output_columns:
        if column in passed:
            continue
        upstream = reflected_column(column.scalar_expr).value
        if upstream in inputs:
            mapping[column] = upstream
    return mapping | passed


def _through(relation: ir.RelationExpr, source: ir.RelationExpr) -> dict[Attribute, Result]:
    """Each output column `_one_to_one` maps through a call, with why the call
    keeps different values different (`reflected_column`)."""
    passed = _pass_through(relation, source)
    return {column: reflected_column(column.scalar_expr) for column in _one_to_one(relation, source) if column not in passed}


def _inverse(down: dict[Attribute, Attribute]) -> dict[Attribute, tuple[Attribute, ...]]:
    """Each input attribute `down` reaches, with every attribute mapped onto it."""
    back: dict[Attribute, tuple[Attribute, ...]] = {}
    for own, upstream in down.items():
        back[upstream] = (*back.get(upstream, ()), own)
    return back


def _row_preserving(relation: ir.RelationExpr, source: ir.RelationExpr) -> _Delegation:
    """Each output row is one input row, so every input dependency holds."""
    down: dict[Attribute, Attribute] = {own: upstream for own, upstream in _one_to_one(relation, source).items()}
    down[RowIdentity(relation)] = RowIdentity(source)
    return _Delegation(
        source, down, _inverse(down), "Determined in the input",
        computed=_computed(relation, source), through=_through(relation, source),
    )


def _grouped(relation: ir.RelationExpr, source: ir.RelationExpr) -> _Delegation:
    """Each output row stands for input rows that share its pass-through values.

    Two output rows that agree on some of those values have representatives
    that agree on them, so whatever they determine in the input is equal for
    the two representatives. That carries back to an output column only if it
    is a pass-through value (or, for an aggregate's AnyAggregate column, a
    value constant across the group); and to the Row Identity because one
    input row belongs to one output row.
    """
    down: dict[Attribute, Attribute] = {own: upstream for own, upstream in _one_to_one(relation, source).items()}
    back = _inverse(down)
    back[RowIdentity(source)] = (RowIdentity(relation),)
    if isinstance(relation, ir.Aggregate):
        grouping = frozenset(down[column] for column in relation.grouping_outputs if column in down)
        constant = _closure(source, grouping, frozenset()).value.columns
        down = {column: upstream for column, upstream in down.items() if column in relation.grouping_outputs}
        for column in relation.output_columns:
            # Count-sensitive and opaque aggregates are new values.
            upstream = _picked_input(column.scalar_expr)
            if upstream is not None and upstream in constant:
                back[upstream] = (*back.get(upstream, ()), column)
    # A computed column of an Aggregate that is not a grouping item wraps its
    # value in AnyAggregate, so only grouping items and DISTINCT values remain.
    through = {column: proof for column, proof in _through(relation, source).items() if column in down}
    return _Delegation(source, down, back, "Determined in the input rows", computed=_computed(relation, source), through=through)


def _picked(aggregate: ir.Aggregate, base: _Delegation) -> list[_Delegation]:
    """Each output row of an aggregate, seen through one AnyAggregate of an
    input column (min, max, any_value, a column the grouping determines): its value is that
    column's value on one row of the group, NULL only if the group has a NULL
    there. Groups are disjoint, so two output rows' picked rows are distinct
    input rows, and a one-column Unique Set of the input makes the picked
    column one of the output. One column at a time: two aggregates may pick
    different rows (`min(key1), max(key2)` of a composite key)."""
    source = base.input
    delegations = []
    for column in aggregate.output_columns:
        upstream = _picked_input(column.scalar_expr)
        if upstream is None or upstream not in source.output_columns:
            continue  # Other aggregates are no one row's value.
        back = dict(base.back)
        back[upstream] = tuple(dict.fromkeys((*back.get(upstream, ()), column)))
        delegations.append(_Delegation(
            source, base.down | {column: upstream}, back, "Determined in the row the aggregate picks",
            lambda reached, is_definite, column=column: column in reached, base.computed,
        ))
    return delegations


def _picked_input(expression: ir.ScalarExpr) -> ir.OutputColumn | None:
    """The input column whose value on the row an AnyAggregate picks
    `expression` is a one-to-one function of: the AnyAggregate of that
    column, or one with a one-to-one function inside it or around it
    (`max(empno + 1)`, `max(empno) + 1` over integers: `reflected_operand`)."""
    match reflected_operand(expression).value.closed:
        case ir.AnyAggregate(input=value):
            return reflected_column(value).value
        case _:
            return None


def _computed(relation: ir.RelationExpr, source: ir.RelationExpr) -> dict[Attribute, frozenset[Attribute]]:
    """Paulley §3.1.4: each column computed from columns of `source` by a
    function that respects their equality (`respected_inputs`), with those
    columns. Any pure function of columns compared by identity does; under
    NOCASE `'a' = 'A'` while `upper(x) || x` tells them apart, and a DOUBLE's
    `-0.0 = 0.0` while its text does not."""
    computed: dict[Attribute, frozenset[Attribute]] = {}
    for column in relation.output_columns:
        if isinstance(column.scalar_expr, ir.ColumnRef):
            continue  # Pass-through columns map back directly.
        inputs = respected_inputs(column.scalar_expr).value
        if inputs is not None and all(read in source.output_columns for read in inputs):
            computed[column] = frozenset(inputs)
    return computed


def _join_side(join: ir.Join, left: bool) -> _Delegation:
    side = join.left if left else join.right
    offset = 0 if left else len(join.left.output_columns)
    down: dict[Attribute, Attribute] = {
        own: upstream for own, upstream in zip(join.output_columns[offset:offset + len(side.output_columns)], side.output_columns)
    }
    down[RowIdentity(side)] = RowIdentity(side)
    back = _inverse(down)
    if left not in _padded_sides(join):
        return _Delegation(side, down, back, "Determined in the joined input")

    def valid(reached, is_definite) -> bool:
        # A padded side's columns are all NULL on padded rows. Comparing two
        # rows as input rows is sound when they are both matched or both
        # padded: when some reached column of the side is NULL only on padded
        # rows (Paulley's η), or when the other side fixes which rows match.
        for attribute in reached:
            if attribute == RowIdentity(side) or (attribute in down and is_definite(attribute)):
                return True
            if attribute in down and isinstance(attribute, ir.OutputColumn):
                if _null_sources(attribute).value <= {Padding(join, left)}:
                    return True
        if join.kind == "full":
            return False  # The other side pads too: its columns may be NULL.
        status = _match_status(join, left)
        return status is not None and status <= set(reached)

    return _Delegation(side, down, back, "Determined in the null-supplying input", valid)


def _match_status(join: ir.Join, padded_left: bool) -> frozenset[Attribute] | None:
    """Attributes of the side opposite the padding that fix which rows match."""
    if join.kind not in {"left", "right", "full"}:
        return None
    preserved = join.right if padded_left else join.left
    outputs = _join_outputs(join)
    referenced = set()
    for conjunct in join.conjuncts:
        operands = _recognized_operands(conjunct)
        if operands is not None:
            reads = [operand.column for operand in operands if isinstance(operand, ir.ColumnRef)]
        else:
            # Paulley Lemma 9 (L6): a pure conjunct is fixed by the preserved
            # columns it reads, when it respects their equality (under NOCASE
            # `'a' = 'A'` while `x LIKE 'a%'` tells them apart).
            inputs = ir.determinants(conjunct)
            reads = [column for column in inputs or () if column in preserved.output_columns]
            if inputs is None or not all(respects_equality(conjunct, column).value for column in reads):
                # Volatile, opaque, or read under a collation: only the preserved row fixes it.
                return frozenset({RowIdentity(preserved)})
        referenced.update(outputs[column] for column in reads if column in preserved.output_columns)
    return frozenset(referenced)


def _recognized_operands(conjunct: ir.ScalarExpr) -> tuple[ir.ScalarExpr, ...] | None:
    """A recognized conjunct's operands, when each is a column or a literal."""
    match conjunct:
        case ir.Equality(left=left, right=right) | ir.NullSafeEquality(left=left, right=right):
            operands: tuple[ir.ScalarExpr, ...] = (left, right)
        case ir.IsNull(operand=operand) | ir.IsNotNull(operand=operand):
            operands = (operand,)
        case _:
            return None
    if all(isinstance(operand, ir.ColumnRef | ir.Constant | ir.NullLiteral) for operand in operands):
        return operands
    return None


def _join_outputs(join: ir.Join) -> dict[ir.OutputColumn, ir.OutputColumn]:
    """Each input column of `join` with the output column passing it through."""
    return dict(zip((*join.left.output_columns, *join.right.output_columns), join.output_columns))


# Functional dependencies ---------------------------------------------------------


@cache
def _accepted_by_relation() -> dict[ir.RelationExpr | None, list[tuple[int, Property, tuple[Result[bool], ...]]]]:
    """Accepted Unique Sets and Functional Dependencies by the relation all
    their columns belong to, in acceptance order (None: no column, so any relation's)."""
    arena = current_arena()
    found: dict[ir.RelationExpr | None, list[tuple[int, Property, tuple[Result[bool], ...]]]] = {}
    for position, (claim, accepted) in enumerate(arena.accepted.items()):
        match claim:
            case UniqueSet(columns=columns):
                pass
            case FunctionalDependency(determinant=determinant, dependent=dependents):
                columns = determinant | dependents
            case _:
                continue  # Other Knowledge is no dependency.
        relation = arena.program.relation_of(frozenset(columns)) if columns else None
        if columns and relation is None:
            continue  # Columns of several relations are no relation's dependency.
        found.setdefault(relation, []).append((position, claim, accepted))
    return found


def _accepted_about(relation: ir.RelationExpr) -> list[tuple[Property, tuple[Result[bool], ...]]]:
    """The accepted claims `_functional_dependencies` may read for `relation`, in acceptance order."""
    index = _accepted_by_relation()
    return [(claim, accepted) for _, claim, accepted in sorted([*index.get(relation, ()), *index.get(None, ())], key=lambda item: item[0])]


@analysis(Stratum.FUNCTIONAL_DEPENDENCY)
def _functional_dependencies(relation: ir.RelationExpr) -> Result[Dependencies]:
    """The dependencies `relation` introduces itself, each with its evidence."""
    dependencies: Dependencies = {}

    def add(determinant, dependent: Attribute, strict: bool, evidence: Result[bool]) -> None:
        dependency = Dependency(frozenset(determinant), dependent, strict)
        dependencies[dependency] = dependencies[dependency] | evidence if dependency in dependencies else evidence

    identity = RowIdentity(relation)
    columns = set(relation.output_columns)
    for claim, accepted in _accepted_about(relation):
        match claim:
            case NonNullUniqueSet():
                pass  # Also accepted as its Unique Set, which adds the dependency once.
            case UniqueSet(columns=known) if known <= columns:
                add(known, identity, False, any_of(accepted))
            case FunctionalDependency(determinant=determinant, dependent=dependents) if determinant | dependents <= columns:
                for dependent in dependents:
                    add(determinant, dependent, False, any_of(accepted))
            case _:
                pass  # Other Knowledge is not a dependency of this relation.

    for column in relation.output_columns:
        match column.scalar_expr:
            case ir.Constant() | ir.NullLiteral():
                add((), column, True, Result(True, "A literal is constant", (column,)))
            case _:
                pass  # Other expressions introduce no dependency here.

    relation = relation.closed

    if isinstance(relation, ir.SetOperation) and relation.operator == "union":
        for column in relation.output_columns:
            constant = _constant_value(column)
            if constant.value is not None:
                add((), column, True, Result(True, "The UNION column is constant", (column,), [constant]))
            if _identity_comparison(column).value:
                equal = _equal_columns(column)
                for other in equal.value - {column}:
                    add((other,), column, True, Result(True, "The UNION columns are equal", (column, other), [equal]))

    match relation:
        case ir.Filter(input=source, conjuncts=conjuncts):
            outputs = {upstream: own for own, upstream in _pass_through(relation, source).items()}
            for determinant, dependent, evidence in _equality_dependencies(conjuncts, outputs, "WHERE"):
                add(determinant, dependent, True, evidence)
        case ir.Join():
            for determinant, dependent, strict, evidence in _join_dependencies(relation):
                add(determinant, dependent, strict, evidence)
        case ir.Aggregate(grouping_outputs=grouping):
            add(grouping, identity, True, Result(True, "GROUP BY makes its grouping columns a key", (relation,)))
        case ir.Distinct():
            add(relation.output_columns, identity, True, Result(True, "DISTINCT makes its output columns a key", (relation,)))
        case ir.QualifyByPartition(partition_outputs=partition):
            add(partition, identity, True, Result(True, "One row is kept per partition", (relation,)))
        case ir.SetOperation(distinct=True):
            add(relation.output_columns, identity, True, Result(True, f"{relation.operator.upper()} removes duplicate rows", (relation,)))
        case ir.Limit(count=int() as count) if count <= 1:
            add((), identity, True, Result(True, "LIMIT keeps at most one row", (relation,)))
        case ir.Project():
            for determinant, dependent, strict, evidence in _merged_key_dependencies(relation):
                add(determinant, dependent, strict, evidence)
        case ir.Alias() | ir.NamedRelation() | ir.Limit() | ir.SetOperation() | ir.OpaqueRelation():
            pass
        case _:
            assert_never(relation)
    return Result(dependencies, "Functional dependencies", (relation,), list(dependencies.values()))


def _equality_dependencies(conjuncts: tuple[ir.ScalarExpr, ...], outputs: dict[ir.OutputColumn, ir.OutputColumn], clause: str):
    """Dependencies of conjuncts that hold on every row: `a = b` and
    `a IS NOT DISTINCT FROM b` both ways, `a = literal` (or IS NOT DISTINCT
    FROM it) and `a IS NULL` from the empty set, and `b = f(x...)` from
    `x...` (Paulley Claim 20) when f respects their equality."""
    for conjunct in conjuncts:
        evidence = Result(True, f"{clause} conjunct", (conjunct,))
        match conjunct:
            case ir.Or():
                for column in _predicate_constants((conjunct,)):
                    if column in outputs:
                        yield (), outputs[column], evidence
                for first, second in _predicate_equalities((conjunct,)):
                    if first in outputs and second in outputs and _identity_comparison(second).value:
                        yield (outputs[first],), outputs[second], evidence
            # An equality with a lossy cast, or under a collation, relates
            # values that differ: it gives no dependency (`fixes`).
            # IS NOT DISTINCT FROM equates NULLs too, so NULL agrees with NULL.
            case (
                ir.Equality(left=ir.ColumnRef(column=first) as left, right=ir.ColumnRef(column=second) as right)
                | ir.NullSafeEquality(left=ir.ColumnRef(column=first) as left, right=ir.ColumnRef(column=second) as right)
            ) if first in outputs and second in outputs:
                if fixes(right, left).value:
                    yield (outputs[first],), outputs[second], evidence
                if fixes(left, right).value:
                    yield (outputs[second],), outputs[first], evidence
            case (
                ir.Equality(left=ir.ColumnRef(column=column) as operand, right=ir.Constant() as constant)
                | ir.Equality(left=ir.Constant() as constant, right=ir.ColumnRef(column=column) as operand)
                | ir.NullSafeEquality(left=ir.ColumnRef(column=column) as operand, right=ir.Constant() as constant)
                | ir.NullSafeEquality(left=ir.Constant() as constant, right=ir.ColumnRef(column=column) as operand)
            ) if column in outputs:
                if fixes(operand, constant).value:
                    yield (), outputs[column], evidence
            case ir.IsNull(operand=ir.ColumnRef(column=column)) if column in outputs:
                yield (), outputs[column], evidence
            case ir.Equality(left=left, right=right):
                for target, value in ((left, right), (right, left)):
                    # The comparison must lose nothing, or `b` equals `f(x)` for values of `b` that differ.
                    if not (isinstance(target, ir.ColumnRef) and target.column in outputs and fixes(target, value).value):
                        continue
                    inputs = respected_inputs(value).value
                    if inputs is not None and all(column in outputs for column in inputs):
                        yield tuple(outputs[column] for column in inputs), outputs[target.column], evidence
                    # One-to-one: `b = a + 1` also gives b -> a, the comparison fixing each side.
                    source = reflected_column(value).value
                    if source in outputs:
                        yield (outputs[target.column],), outputs[source], evidence
            case _:
                pass  # Other conjuncts only remove rows.


def _join_dependencies(join: ir.Join):
    from sqlassert.rules.join_cardinality import many_to_one_join

    outputs = _join_outputs(join)
    if join.kind == "semi":
        # The matched right row satisfies ON; only left columns are output.
        for determinant, dependent, strict_evidence in _equality_dependencies(join.conjuncts, outputs, "ON"):
            yield determinant, dependent, True, strict_evidence
        yield from _matched_dependencies(join, outputs)
        return
    if join.kind == "anti":
        return  # No right row satisfies ON.
    left, right = RowIdentity(join.left), RowIdentity(join.right)
    identity = RowIdentity(join)
    yield (left, right), identity, True, Result(True, "A joined row is one row of each input", (join,))
    # For a full join this holds only on rows with a left input row.
    if join.kind in {"inner", "left", "cross", "full"}:
        proof = many_to_one_join(join)
        if proof.value:
            yield (left,), identity, join.kind != "full", proof
            yield (left,), right, join.kind != "full", proof
    if join.scalar_subquery and join.predicate is not None:
        # Which rows a correlated scalar subquery matches depends only on the
        # outer columns its WHERE reads, when that WHERE is a pure function.
        inputs = ir.determinants(join.predicate)
        if inputs is not None:
            outer = tuple(outputs[column] for column in inputs if column in join.left.output_columns)
            yield outer, right, True, Result(True, "A correlated scalar subquery's row depends only on the outer columns its WHERE reads", (join,))
    match join.kind:
        case "inner" | "cross":
            for determinant, dependent, strict_evidence in _equality_dependencies(join.conjuncts, outputs, "ON"):
                yield determinant, dependent, True, strict_evidence
        case "left" | "right":
            yield from _outer_on_dependencies(join, outputs, padded_left=join.kind == "right")
        case "full":
            yield from _full_on_dependencies(join, outputs)
        case "semi" | "anti":
            raise AssertionError("semi and anti joins return above")
        case _:
            assert_never(join.kind)


def _matched_dependencies(join: ir.Join, outputs: dict[ir.OutputColumn, ir.OutputColumn]):
    """A semi join's dependencies through a column of the matched right row:
    every matched row satisfies ON, so where ON pins a right column to a left
    column or a literal, that fixes it, and it fixes each left column ON pins
    to it. `d.deptno = e.mgr AND d.deptno = e.comm` gives mgr -> comm."""
    right = join.right.output_columns
    pairs: list[tuple[ir.ColumnRef, ir.ScalarExpr, ir.ScalarExpr]] = []
    for conjunct in join.conjuncts:
        match conjunct:
            case ir.Equality(left=first, right=second) | ir.NullSafeEquality(left=first, right=second):
                pairs.extend((other, value, conjunct) for other, value in ((first, second), (second, first)) if isinstance(other, ir.ColumnRef) and other.column in right)
            case _:
                pass  # Other conjuncts pin nothing.
    for matched, value, conjunct in pairs:
        # What fixes the right column: a left column or a literal it is pinned to.
        match value:
            case ir.ColumnRef(column=source) if source in outputs and fixes(matched, value).value:
                determinant: tuple[ir.OutputColumn, ...] = (outputs[source],)
            case ir.Constant() if fixes(matched, value).value:
                determinant = ()
            case _:
                continue
        column = matched.column
        for other, bound, other_conjunct in pairs:
            if other.column is column and other_conjunct is not conjunct and isinstance(bound, ir.ColumnRef) and bound.column in outputs:
                if fixes(bound, other).value:
                    evidence = Result(True, f"ON conjuncts equal through {quoted(column.name)} of the matched right row", (conjunct, other_conjunct))
                    yield determinant, outputs[bound.column], True, evidence


def _outer_on_dependencies(join: ir.Join, outputs: dict[ir.OutputColumn, ir.OutputColumn], padded_left: bool):
    """Paulley Lemma 9: what a left or right join's ON condition still guarantees.

    The preserved row fixes whether a row matched, and a matched row satisfies
    the condition, so the preserved side's ON columns determine every column
    of the padded side the condition binds to them or to a literal. Equalities
    within the padded side stay strict (padded rows are NULL on both sides);
    a cross-side equality is lax from the padded side. IS NOT DISTINCT FROM
    binds as `=` does: a matched row's sides are equal or both NULL, and a
    padded row's padded side is NULL, whatever the preserved side holds.
    """
    padded = join.left if padded_left else join.right
    status = _match_status(join, padded_left)
    assert status is not None
    for conjunct in join.conjuncts:
        evidence = Result(True, "ON conjunct of an outer join", (conjunct,))
        match conjunct:
            case ir.Equality(left=first, right=second) | ir.NullSafeEquality(left=first, right=second):
                pairs = ((first, second), (second, first))
            case ir.IsNull(operand=ir.ColumnRef(column=column)) if column in padded.output_columns:
                # NULL on matched rows and on padded rows alike.
                yield (), outputs[column], True, evidence
                continue
            case _:
                continue
        for bound, value in pairs:
            if not (isinstance(bound, ir.ColumnRef) and bound.column in padded.output_columns):
                continue
            match value:
                case ir.ColumnRef(column=other) if other in padded.output_columns:
                    if fixes(bound, value).value:
                        yield (outputs[other],), outputs[bound.column], True, evidence
                case ir.ColumnRef(column=other):
                    if fixes(bound, value).value:
                        yield status, outputs[bound.column], True, evidence
                    if fixes(value, bound).value:
                        yield (outputs[bound.column],), outputs[other], False, evidence
                case ir.Constant() if fixes(bound, value).value:
                    yield status, outputs[bound.column], True, evidence
                case _:
                    pass  # A NULL, an unpinned constant, or an expression binds nothing.


def _full_on_dependencies(join: ir.Join, outputs: dict[ir.OutputColumn, ir.OutputColumn]):
    """Paulley Lemma 10: what a full join's ON condition still guarantees.

    Both sides pad, so only a cross-side `=` survives, laxly: a non-null
    operand witnesses a real row on its side, and with the other ON columns
    of that side it fixes which rows the row matches, each equal to it. Each
    side's padded rows are unconstrained by ON, so a padded-side equality, a
    literal, or IS NULL gives nothing; IS NOT DISTINCT FROM is not followed.
    """
    for padded_left in (False, True):
        padded = join.left if padded_left else join.right
        status = _match_status(join, padded_left)
        assert status is not None
        for conjunct in join.conjuncts:
            evidence = Result(True, "ON conjunct of a full join", (conjunct,))
            match conjunct:
                case ir.Equality(left=first, right=second):
                    for bound, value in ((first, second), (second, first)):
                        match bound, value:
                            case ir.ColumnRef(column=column), ir.ColumnRef(column=other) if (
                                column in padded.output_columns and other not in padded.output_columns and fixes(bound, value).value
                            ):
                                yield status | {outputs[other]}, outputs[column], False, evidence
                            case _:
                                pass  # Within one side, or not a column: ON holds on matched rows only.
                case _:
                    pass  # Other conjuncts hold on matched rows only.


def _merged_key_dependencies(project: ir.Project):
    """A FULL join on a key of both inputs, projected as the coalesced key.

    `SELECT coalesce(a.k, b.k) AS k FROM a FULL JOIN b ON a.k = b.k` (the
    merged column of `USING (k)` is one): when the pairs of columns the ON
    equates (`=` or `IS NOT DISTINCT FROM`) are every conjunct of it, a Unique Set of `a` on the left ones and
    of `b` on the right ones, the coalesced columns are a Unique Set of the
    join's rows, laxly: a row's non-NULL key value is that of its `a` row, of
    its `b` row, or of both, equal (the comparison loses nothing and the
    coalesce keeps the value), so two rows with it share an `a` row or a `b`
    row (excluded: each repeats only on a repeated key) or one is an unmatched
    row whose key equals one of the other, which ON would have matched. A row
    with a NULL key part is unmatched and coalesces to NULL, and the Unique Set
    does not constrain it (`IS NOT DISTINCT FROM` also matches NULL to NULL,
    which merges to the same NULL; a non-NULL value matches as with `=`). Another ON conjunct would leave two unmatched rows
    of one value, so it gives nothing. Rows a WHERE drops keep the property."""
    found = _full_join_beneath(project)
    if found is None:
        return
    join, outputs = found
    inputs = {output: column for column, output in _join_outputs(join).items()}
    pairs: list[tuple[ir.OutputColumn, ir.OutputColumn]] = []
    for conjunct in join.conjuncts:
        match conjunct:
            case ir.Equality(left=ir.ColumnRef(column=first) as one, right=ir.ColumnRef(column=second) as other) | ir.NullSafeEquality(
                left=ir.ColumnRef(column=first) as one, right=ir.ColumnRef(column=second) as other
            ):
                for left, right in ((first, second), (second, first)):
                    if left in join.left.output_columns and right in join.right.output_columns:
                        if not exact_comparison(one, other).value:
                            return
                        pairs.append((left, right))
                        break
                else:
                    return  # An equality within one input holds on matched rows only.
            case _:
                return  # Any other conjunct leaves matched rows unrelated to equal keys.
    if not pairs:
        return
    passed = _pass_through(project, project.input)
    choices: list[list[ir.OutputColumn]] = [[] for _ in pairs]
    for column in project.output_columns:
        match column.scalar_expr:
            case ir.Coalesce(arguments=(ir.ColumnRef(column=first), ir.ColumnRef(column=second))):
                # USING's merged column reads the columns its own Project passes through.
                first, second = passed.get(first, first), passed.get(second, second)
                if first not in outputs or second not in outputs or scalar_typing(column.scalar_expr).value is None:
                    continue
                taken = (inputs[outputs[first]], inputs[outputs[second]])
                for index, (left, right) in enumerate(pairs):
                    if taken in ((left, right), (right, left)):
                        choices[index].append(column)
            case _:
                pass
    if not all(choices):
        return
    left_key, right_key = frozenset(left for left, _ in pairs), frozenset(right for _, right in pairs)
    proof = unique_set(left_key) & unique_set(right_key)
    if not proof.value:
        return
    evidence = Result(True, "A FULL join on a key of both inputs matches each key value once", (project,), [proof])
    for determinant in product(*choices):
        yield determinant, RowIdentity(project), False, evidence


def _full_join_beneath(project: ir.Project) -> tuple[ir.Join, dict[ir.OutputColumn, ir.OutputColumn]] | None:
    """The FULL join under `project`, through the filters between them, with
    each column of the project's input mapped to the join's output column it
    passes through."""
    source = project.input
    mapping: dict[ir.OutputColumn, ir.OutputColumn] = {column: column for column in source.output_columns}
    while isinstance(source, ir.Filter):
        through = _pass_through(source, source.input)
        mapping = {column: through[passed] for column, passed in mapping.items() if passed in through}
        source = source.input
    return (source, mapping) if isinstance(source, ir.Join) and source.kind == "full" else None


def minimal_keys(
    relation: ir.RelationExpr, max_size: int = 3, columns: tuple[ir.OutputColumn, ...] | None = None,
) -> list[tuple[ir.OutputColumn, ...]]:
    """The minimal Unique Sets of `relation` among `columns` (all its output
    columns by default), in output order.

    Every one of up to `max_size` columns, smallest first, within the Arena's
    search budget: a size with more combinations left to try than the budget
    is skipped, and every larger one. When none is found, one minimal set
    found by shrinking all the columns.

    The search leans on closure being monotone: a subset of a set that is not
    unique is not unique either, so every Unique Set within columns `within`
    holds each column the others of `within` cannot do without.
    """
    if columns is None:
        columns = relation.output_columns

    def unique(members: tuple[ir.OutputColumn, ...]) -> bool:
        return RowIdentity(relation) in _closure(relation, frozenset(members), frozenset(members)).value.columns

    if not columns or not unique(columns):
        return []
    singletons = max_size >= 1 and current_arena().within_budget(relation, 1, len(columns))
    keys: list[tuple[ir.OutputColumn, ...]] = [(column,) for column in columns if singletons and unique((column,))]
    if not singletons:
        return _shrunk(columns, (), unique)
    # A larger minimal key avoids every singleton key. If the other columns
    # cannot determine the row, neither can any subset of them.
    within = tuple(column for column in columns if (column,) not in keys)
    if max_size <= 1 or (keys and (len(within) < 2 or not unique(within))):
        return keys or _shrunk(columns, (), unique)
    needed = _required(within, unique)
    if not keys and needed and unique(needed):
        return [needed]  # Every Unique Set holds them: the only minimal one.
    everywhere = needed if not keys else ()
    position = {column: index for index, column in enumerate(columns)}
    for size in range(2, max_size + 1):
        found = []
        if len(needed) <= size:
            optional = tuple(column for column in within if column not in needed)
            if not current_arena().within_budget(relation, size, comb(len(optional), size - len(needed))):
                break
            for extra in combinations(optional, size - len(needed)):
                members = tuple(sorted((*needed, *extra), key=position.__getitem__))
                if not any(set(key) <= set(members) for key in keys) and unique(members):
                    found.append(members)
        keys.extend(sorted(found, key=lambda members: [position[column] for column in members]))
        # A larger key holding every needed column avoids each column that
        # completes them to a key found here.
        excluded = {column for key in found if len(key) == len(needed) + 1 for column in key if column not in needed}
        if excluded and size < max_size:
            within = tuple(column for column in within if column not in excluded)
            if not unique(within):
                break
            needed = _required(within, unique)
    return keys or _shrunk(columns, everywhere, unique)


type _Unique = Callable[[tuple[ir.OutputColumn, ...]], bool]


def _required(within: tuple[ir.OutputColumn, ...], unique: _Unique) -> tuple[ir.OutputColumn, ...]:
    """The columns of `within` in every Unique Set within it: a set lacking
    one is a subset of the others, which are not unique.

    Asked of halves first: when `within` without a block of columns is
    unique, so is `within` without any one of them, and none is required."""
    found: set[ir.OutputColumn] = set()

    def search(block: tuple[ir.OutputColumn, ...]) -> None:
        if unique(tuple(column for column in within if column not in block)):
            return
        if len(block) == 1:
            found.add(block[0])
            return
        half = len(block) // 2
        search(block[:half])
        search(block[half:])

    half = len(within) // 2
    for block in (within[:half], within[half:]):
        if block:
            search(block)
    return tuple(column for column in within if column in found)


def _shrunk(columns: tuple[ir.OutputColumn, ...], required: tuple[ir.OutputColumn, ...], unique: _Unique) -> list[tuple[ir.OutputColumn, ...]]:
    """One minimal Unique Set: `columns`, each dropped in turn while the rest
    stay unique. A `required` column stays without asking: dropping it leaves
    a subset of the others, which are not unique.

    Dropped a block at a time: when the rest without the whole block is
    unique, so is the rest after dropping each prefix of it, so one by one
    would drop them all; otherwise each half is tried in turn."""
    members = columns

    def drop(block: tuple[ir.OutputColumn, ...]) -> None:
        nonlocal members
        rest = tuple(column for column in members if column not in block)
        if rest and unique(rest):
            members = rest
        elif len(block) > 1:
            half = len(block) // 2
            drop(block[:half])
            drop(block[half:])

    optional = tuple(column for column in columns if column not in required)
    if optional:
        drop(optional)
    return [members]
