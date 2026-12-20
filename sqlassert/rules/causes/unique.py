"""Why a Unique Set assertion is UNKNOWN: the relations it passes through,
down to the Causes that lose it (CONTEXT.md, Cause).

The walk reads the closure `unique_set` took and the analyses that closure
ran; it proves nothing of its own, so it never changes an outcome. At each
relation it asks one question, whether the asserted columns reach its Row
Identity there, and follows the inputs that decide it:

- an Alias, projection, filter, LIMIT, semi or anti join passes the question
  to its input; a CTE or view is a Step of its own, over its body; an
  asserted column a projection computes without keeping its input's values
  apart is a Cause there;
- a join must match each row of the input the columns fix at most once in
  the other; a many-to-one join repeats no left row, so the walk follows its
  left input (a one-to-many one, its right). A join that falls short is a
  Cause, with its Unproved Join Reason for that direction and the key the
  matched input misses;
- a UNION needs a column that separates its inputs and each input unique; an
  EXCEPT ALL or INTERSECT ALL keeps its left input's rows;
- any other relation (a table, a GROUP BY, a DISTINCT) is a Cause when the
  columns miss every key it has: its closest minimal keys, and what each lacks.

A relation where the question is answered PROVED is one line: its proof is
not repeated.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sqlassert import ir
from sqlassert.diagnostics import quoted
from sqlassert.provenance import Origin
from sqlassert.python_engine import Result, current_arena
from sqlassert.reporting import CauseTag, Step
from sqlassert.rules.column_set import Attribute, Closure, RowIdentity
from sqlassert.rules.join_cardinality import Side, _unsupported_under, many_to_one_join, one_to_many_join, unproved_join
from sqlassert.rules.value_typing import respected_inputs, stopping_call, untyped_source
from sqlassert.rules.uniqueness import (
    _closure, _definiteness, _functional_dependencies, _one_to_one, _tag_constants, _union_arms, _union_input_closures,
)

# Who can act on each Unproved Join Reason. A cascade is no Cause of its own:
# the walk follows it to the join or relation below that is.
_JOIN_TAGS: dict[str, CauseTag] = {
    "unsupported": "sqlassert", "unresolved-key": "sqlassert", "untyped-key": "sqlassert", "expression-key": "sqlassert",
    "unconstrained": "sql", "partial-key": "sql", "undeclared-key": "declare",
    # An untyped key from a table with no declared type: declaring the table fixes it.
    "table": "declare",
}

# Codes of a relation's own key gap: folded into the join that matches it.
_KEY_GAPS = {"missing-key-columns", "no-unique-set", "nullable-key", "undeclared-table"}

# The longest relation text shown before it is shortened.
_WIDTH = 80

# Hidden outputs (a GROUP BY or PARTITION BY key not selected) are named so.
_HIDDEN = "\0"


@dataclass(frozen=True)
class _Place:
    """How the relation being walked is named, and where it is written."""

    subject: str
    origin: Origin | None = None


def null_causes(columns: frozenset[ir.OutputColumn], place: _Place) -> tuple[Step, ...]:
    from sqlassert.rules.causes.nulls import null_causes as causes  # The null walk names places as this module does.

    return causes(columns, place)


def explain_unique_set(columns: frozenset[ir.OutputColumn], non_null: bool) -> Step | None:
    """Why `columns` is not proved a Unique Set (a Non-Null one when
    `non_null`): a Step for the asserted relation over the relations the
    explanation follows. None when no Cause is found, so the caller falls back
    to the proof itself. Runs inside an analysis session."""
    if (asserted := asserted_relation(columns)) is None:
        return None
    relation, place = asserted
    closure = _closure(relation, frozenset(columns), frozenset(columns))
    unique = RowIdentity(relation) in closure.value.columns
    steps = () if unique else walk_unique(closure, place)
    nullable = null_causes(columns, place) if non_null else ()
    named = names(column for column in relation.output_columns if column in columns)
    top = Step(f"{place.subject}: {'unique' if unique else 'not unique'} on {named}", unique, None, steps=(*steps, *nullable))
    return top if top.causes() else None


def explain_dependency(determinant: frozenset[ir.OutputColumn], dependent: frozenset[ir.OutputColumn]) -> Step | None:
    """Why `determinant` is not proved to determine `dependent`: for each
    dependent column the closure misses, the walk down to where its value is
    no longer fixed by the determinant's."""
    if (asserted := asserted_relation(determinant | dependent)) is None:
        return None
    relation, place = asserted
    closure = _closure(relation, frozenset(determinant), frozenset(determinant))
    missed = [column for column in relation.output_columns if column in dependent and column not in closure.value.columns]
    steps = tuple(step for column in missed for step in walk_dependent(closure, column, place))
    top = Step(f"{place.subject}: {names(column for column in relation.output_columns if column in determinant)} does not determine "
               f"{names(missed)}", False, None, steps=steps)
    return top if top.causes() else None


def walk_dependent(closure: Result[Closure], target: ir.OutputColumn, place: _Place) -> tuple[Step, ...]:
    """Why the closure does not reach `target`, a column of its relation: the
    walk follows the input columns its value comes from, to the relation
    whose rows the determinant does not fix (where the Unique Set walk takes
    over) or the expression that loses it."""
    relation = closure.value.relation.closed
    place = own_place(relation, place)
    if target in closure.value.columns:
        return ()
    match relation:
        case ir.Alias(source=source) | ir.NamedRelation(body=ir.RelationExpr() as source) | ir.Filter(input=source) | ir.Limit(input=source) | ir.Join(kind="semi" | "anti", left=source):
            return _follow_value(closure, target, source, place)
        case ir.Project(input=source):
            at = _Place(place.subject, _spanned(relation.origin, place))
            if target not in _one_to_one(relation, source) and not isinstance(target.scalar_expr, ir.ColumnRef):
                read = ir.determinants(target.scalar_expr)
                if read is None:
                    return (computed_column(target, at),)
                inner = _input(closure, source)
                if inner is not None and all(column in inner.value.columns for column in read):
                    # Its inputs are fixed, yet two equal inputs may give it different values.
                    written = brief(target.origin.detail.rsplit(" AS ", 1)[0])
                    details = (respected_inputs(target.scalar_expr).reason, _RESPECTS_HINT)
                    return (Step(f"{quoted(target.name)} = {written}: inputs that compare equal may give it different values", False, at.origin,
                                 "sqlassert", "not-identity", details),)
            return _follow_value(closure, target, source, place)
        case ir.Join():
            side = join_side(relation, target)
            if side is None:
                return (_keys(closure, relation, place),)
            matched, source = side
            inner = _input(closure, source)
            if inner is None or RowIdentity(source) in closure.value.columns:
                return _follow_value(closure, target, source, place)
            reads = _upstream(target, source)
            below = tuple(step for column in reads for step in walk_dependent(inner, column, side_place(source, relation)))
            if matched == "right" and not many_to_one_join(relation).value:
                return (join_cause(relation, "right", below),)
            return below
        case _:
            # A table, a GROUP BY, a DISTINCT, a set operation: the row decides the value.
            return walk_unique(closure, place)


def join_side(join: ir.Join, column: ir.OutputColumn) -> tuple[Side, ir.RelationExpr] | None:
    """The input a join's output column comes from."""
    if not isinstance(column.scalar_expr, ir.ColumnRef):
        return None
    source = column.scalar_expr.column
    if source in join.left.output_columns:
        return "left", join.left
    if source in join.right.output_columns:
        return "right", join.right
    return None


def _follow_value(closure: Result[Closure], target: ir.OutputColumn, source: ir.RelationExpr, place: _Place) -> tuple[Step, ...]:
    inner = _input(closure, source)
    if inner is None:
        return (Step(f"{place.subject}: sqlassert does not follow {quoted(target.name)} into it", False, place.origin, "sqlassert", "not-followed"),)
    return tuple(step for column in _upstream(target, source) for step in walk_dependent(inner, column, place))


def _upstream(target: ir.OutputColumn, source: ir.RelationExpr) -> tuple[ir.OutputColumn, ...]:
    """The columns of `source` that `target`'s value is computed from."""
    read = ir.determinants(target.scalar_expr) or ()
    return tuple(column for column in read if column in source.output_columns)


def asserted_relation(columns: frozenset[ir.OutputColumn]) -> tuple[ir.RelationExpr, _Place] | None:
    """The relation a marker on `columns` asserts about, and its place; None
    when they belong to no one relation."""
    relation = current_arena().program.relation_of(columns)
    return None if relation is None else (relation, asserted_place(relation))


def asserted_place(relation: ir.RelationExpr) -> _Place:
    """The relation a marker asserts about, named by its Attachment Site."""
    program = current_arena().program
    label = next((site.label for site, node in program.attachment_sites if node is relation), None)
    if label is None and isinstance(relation, ir.NamedRelation | ir.Alias):
        return own_place(relation, _Place(relation.name))
    return _Place("the final SELECT" if label in (None, "Root Select") else label, relation.origin if relation.origin.span else None)


def walk_unique(closure: Result[Closure], place: _Place) -> tuple[Step, ...]:
    """Steps saying why the closure misses its relation's Row Identity, or one
    PROVED Step when it reaches it."""
    relation = closure.value.relation.closed
    place = own_place(relation, place)
    if RowIdentity(closure.value.relation) in closure.value.columns:
        return (Step(f"{place.subject}: unique on {_requested(closure)}", True, place.origin),)
    match relation:
        case ir.Alias(source=source):
            return _follow(closure, source, place)
        case ir.NamedRelation(body=ir.RelationExpr() as body):
            inner = _follow(closure, body, place)
            return (Step(f"{place.subject}: not unique on {_requested(closure)}", False, place.origin, steps=inner),)
        case ir.Project(input=source):
            return _project(closure, relation, source, place)
        case ir.Filter(input=source) | ir.Limit(input=source) | ir.Join(kind="semi" | "anti", left=source):
            return _follow(closure, source, place)
        case ir.Join():
            return _join(closure, relation, place)
        case ir.SetOperation(operator="union"):
            return _union(closure, relation)
        case ir.SetOperation(distinct=False, left=source):
            # EXCEPT ALL and INTERSECT ALL keep left rows, as many as each input allows.
            return _follow(closure, source, place)
        case ir.OpaqueRelation():
            return (_opaque(relation, place),)
        case _:
            return (_keys(closure, relation, place),)


def own_place(relation: ir.RelationExpr, place: _Place) -> _Place:
    """How `relation` is named: an Alias or a CTE or view by itself, a clause
    that keeps one row per key by that clause, anything else as the relation
    that reads it names it."""
    match relation.closed:
        case ir.Alias() as alias:
            return _alias_place(alias)
        case ir.NamedRelation(body=ir.RelationExpr()) as named:
            return _named_place(named)
        case ir.Aggregate(grouping_outputs=grouping):
            return _Place(f"GROUP BY {listed(grouping)}", _spanned(relation.origin, place))
        case ir.Distinct():
            return _Place("SELECT DISTINCT", _spanned(relation.origin, place))
        case ir.QualifyByPartition(partition_outputs=partition):
            return _Place(f"one row per {names(partition)}", _spanned(relation.origin, place))
        case ir.SetOperation(operator=operator, distinct=distinct):
            return _Place(f"{operator.upper()}{'' if distinct else ' ALL'}", _spanned(relation.origin, place))
        case _:
            return place


def _spanned(origin: Origin, place: _Place) -> Origin | None:
    return origin if origin.span is not None else place.origin


def _follow(closure: Result[Closure], source: ir.RelationExpr, place: _Place) -> tuple[Step, ...]:
    """The walk of the closure the relation took in `source`."""
    inner = _input(closure, source)
    if inner is None:
        return (Step(f"{place.subject}: sqlassert does not follow the asserted columns into it", False, place.origin, "sqlassert", "not-followed"),)
    return walk_unique(inner, place)


def _input(closure: Result[Closure], source: ir.RelationExpr) -> Result[Closure] | None:
    return next((inner for inner in closure.value.inputs if inner.value.relation is source), None)


def _alias_place(alias: ir.Alias) -> _Place:
    """A table is named as it is read (`accounts AS a`), a derived table by
    its alias; a CTE or view names itself."""
    match alias.source.closed:
        case ir.NamedRelation(body=None):
            return alias_place(alias)
        case ir.NamedRelation() as named:
            return _named_place(named)
        case _:
            return _Place(f"subquery {alias.name}", alias.origin)


def alias_place(alias: ir.Alias) -> _Place:
    """An Alias, named by its SQL as it is read (`accounts AS a`)."""
    return _Place(brief(alias.origin.detail), alias.origin)


def _named_place(relation: ir.NamedRelation) -> _Place:
    """A CTE or view, named where it is defined."""
    kind = "CTE" if relation.role is ir.RelationRole.CTE else relation.role.value
    return _Place(f"{kind} {relation.name}", relation.origin)


def _project(closure: Result[Closure], project: ir.Project, source: ir.RelationExpr, place: _Place) -> tuple[Step, ...]:
    """A projection passes the question to its input, except for an asserted
    column it computes so that two input rows may give it one value."""
    _, requested, _ = closure.subjects
    assert isinstance(requested, frozenset)
    kept = _one_to_one(project, source)
    inner = _input(closure, source)
    reached = inner.value.columns if inner is not None else set()

    def loses(column: ir.OutputColumn) -> bool:
        # A constant, or a function of input columns the walk fixes anyway, loses nothing.
        read = ir.determinants(column.scalar_expr)
        return read is None or not all(member in reached for member in read)

    computed = [column for column in project.output_columns if column in requested and column not in kept and loses(column)]
    at = _Place(place.subject, _spanned(project.origin, place))
    causes = tuple(computed_column(column, at) for column in computed)
    passed = any(column in kept for column in requested)
    return (*(_follow(closure, source, place) if passed or not causes else ()), *causes)


# What fixes a computed value, for a Cause where a function does not.
_RESPECTS_HINT = "a function fixes its value only where inputs that compare equal give equal values: -0.0 = 0.0 as a DOUBLE, but not as text"

# What keeps rows apart, for a Cause where a computed key does not.
_KEEPS_HINT = "only a column, or a function that keeps different values different (x + 1 over integers, a CAST that widens), keeps rows apart"


def computed_column(column: ir.OutputColumn, place: _Place) -> Step:
    """A column whose expression may give rows that differ one value, with
    the call that may (`merging_call`)."""
    written = brief(column.origin.detail.rsplit(" AS ", 1)[0])
    if isinstance(column.scalar_expr, ir.OpaqueExpression):
        return Step(f"{quoted(column.name)} = {written}: sqlassert does not model its values", False, place.origin, "sqlassert", "opaque-column")
    merging = merging_call(column.scalar_expr)
    return Step(f"{quoted(column.name)} = {written} may give two rows one value", False, place.origin, "sql", "computed-column",
                (*((merging,) if merging else ()), _KEEPS_HINT))


def merging_call(expression: ir.ScalarExpr) -> str | None:
    """The call in `expression` that may give two values one result, and its
    property function's reason (`stopping_call`), `CAST(s AS INT): a cast
    from VARCHAR to INT may make two values one (...)`; None when no one call
    is to blame."""
    stop = stopping_call(expression)
    if stop is None:
        return None
    call, reason = stop
    return f"{brief(call.description)}: {reason}"


def _opaque(relation: ir.RelationExpr, place: _Place) -> Step:
    construct = _unsupported_under(relation)
    return Step(f"{place.subject}: its rows are not modelled", False, place.origin, "sqlassert", "unsupported",
                (f"{construct} is not supported by sqlassert yet",) if construct else ())


def _join(closure: Result[Closure], join: ir.Join, place: _Place) -> tuple[Step, ...]:
    """A join needs each row of the input the columns fix to match at most
    once in the other input."""
    reached = closure.value.columns
    left, right = RowIdentity(join.left) in reached, RowIdentity(join.right) in reached
    subject = brief(join.origin.detail)
    if left and not right:
        return _matched(closure, join, "right")
    # A many-to-one join repeats no left row: the left input is what is not unique.
    if many_to_one_join(join).value:
        return (*_follow(closure, join.left, place), Step(f"{subject}: many-to-one", True, join.origin))
    if right and not left:
        return _matched(closure, join, "left")
    # A table function's rows have no key: follow the left input, whose rows it repeats.
    if one_to_many_join(join).value and not join.lateral:
        return (*_follow(closure, join.right, place), Step(f"{subject}: one-to-many", True, join.origin))
    return (*_follow(closure, join.left, place), *_matched(closure, join, "right"))


def _matched(closure: Result[Closure], join: ir.Join, matched: Side) -> tuple[Step, ...]:
    """The join as a Cause: a row of the other input may match several rows
    of `matched`, with what `matched` lacks."""
    side = join.right if matched == "right" else join.left
    inner = _input(closure, side)
    if join.lateral and matched == "right":
        return (table_function(join),)
    return (join_cause(join, matched, walk_unique(inner, side_place(side, join)) if inner is not None else ()),)


def table_function(join: ir.Join) -> Step:
    """A lateral table function: its rows have no key to match on."""
    return Step(f"{brief(join.origin.detail)} repeats each row of its left input once per row it returns", False, join.origin, "sql", "table-function")


def join_cause(join: ir.Join, matched: Side, side: tuple[Step, ...]) -> Step:
    """A join whose rows of the other input may each match several rows of
    `matched`: its Unproved Join Reason in that direction; `side`, the walk
    into `matched`, gives the detail (a table's key gap) or the Steps under it."""
    subject = brief(join.origin.detail)
    reason = unproved_join(join, matched)
    if reason is None:
        # Proved in this direction, yet the identity is not reached: a padded side.
        return Step(f"{subject}: its padded rows cannot be told apart", False, join.origin, "sqlassert", "padded-rows", steps=side)
    details: list[str] = []
    nested: list[Step] = []
    # An ON that binds no column of the input: its keys are beside the point.
    binds = reason.reason not in {"unsupported", "unconstrained", "unresolved-key", "untyped-key", "expression-key"}
    for step in side if binds else ():
        if step.tag is not None and not step.steps and step.code in _KEY_GAPS:
            details.extend((step.text, *step.details))
        elif not step.proved:
            nested.append(step)
    if reason.construct is not None:
        details.append(f"{reason.construct} is not supported by sqlassert yet")
    if reason.untyped is not None:
        details.append(_type_lost(reason.untyped, reason.detail))
    merging = _merging_keys(join, matched) if reason.reason == "expression-key" else []
    details.extend(merging)
    code = reason.reason if reason.detail is None else f"{reason.reason} ({reason.detail})"
    # A key the matched input lacks because of something below it: that is the Cause.
    deferred = reason.reason == "no-unique-set" and any(step.causes() for step in nested)
    tag = None if deferred else _JOIN_TAGS.get(reason.detail or "", _JOIN_TAGS.get(reason.reason, "sql"))
    if merging:
        tag = "sql"  # A call that may merge values: the SQL, not sqlassert, matches several rows.
    verb = "is not many-to-one" if matched == "right" else "is not one-to-many"
    return Step(f"{subject} {verb}", False, join.origin, tag, code if tag is not None else None, tuple(details), tuple(nested))


def _merging_keys(join: ir.Join, matched: Side) -> list[str]:
    """For each ON equality, the call in its operand over `matched` that may
    give two of its rows one value (`merging_call`)."""
    side = join.right if matched == "right" else join.left
    found: dict[str, None] = {}
    for equality in join.conjuncts:
        if not isinstance(equality, ir.Equality | ir.NullSafeEquality):
            continue
        for operand in (equality.left, equality.right):
            read = ir.determinants(operand)
            if read and all(column in side.output_columns for column in read) and (merging := merging_call(operand)) is not None:
                found[merging] = None
    return list(found)


def _type_lost(column: ir.OutputColumn, loss: str | None) -> str:
    """Where a join key's type is lost, for an `untyped-key` join."""
    owner = current_arena().program.column_to_parent_relation_index.get(column)
    where = f" (line {column.origin.line})" if column.origin.line else ""
    match loss:
        case "table":
            name = owner.name if isinstance(owner, ir.NamedRelation) else "its table"
            return f"{quoted(column.name)} has no type: {name} is not declared with CREATE TABLE, or not in the catalog"
        case "computed" | "opaque-relation" if not isinstance(owner, ir.OpaqueRelation):
            computed = f"{quoted(column.name)} = {brief(column.origin.detail.rsplit(' AS ', 1)[0])}{where}"
            if (source := untyped_source(column.scalar_expr)) is None:
                return f"{computed} has a type whose equal values need not be identical"
            return f"{computed} has no type sqlassert knows: {_untyped(source, column.scalar_expr.closed)}"
        case "values":
            return f"{quoted(column.name)} of a VALUES list{where} has no type that compares by identity"
        case "set-operation":
            return f"{quoted(column.name)} of a set operation{where} pairs inputs whose types are not known to agree"
        case "opaque-relation":
            return f"{quoted(column.name)} comes from a relation sqlassert does not model"
        case _:
            return f"{quoted(column.name)} does not compare with the other key without a lossy coercion"


def _untyped(source: Result, top: ir.ScalarExpr) -> str:
    """Why a computed key has no type, from the expression in it that loses
    the type (`untyped_source`): the key's own, or one nested in it, named."""
    subject = source.subjects[0]
    match subject:
        case ir.Call():
            why = ("no result type is known for its function", "has no result type sqlassert knows")
        case ir.OpaqueExpression():
            why = ("sqlassert does not model it", "is not modelled by sqlassert")
        case ir.Constant():
            why = ("no type is claimed for the literal in this dialect", "has no type claimed in this dialect")
        case _:
            reason = source.reason[0].lower() + source.reason[1:]
            why = (reason, f"has no type: {reason}")
    if subject is top or not isinstance(subject, ir.ScalarExpr):
        return why[0]
    return f"{brief(subject.origin.detail)} {why[1]}"


def side_place(side: ir.RelationExpr, join: ir.Join) -> _Place:
    """An input of a join, named as it is read."""
    if isinstance(source := side.closed, ir.Alias):
        return _alias_place(source)
    return _Place("its input", join.origin)


def _union(closure: Result[Closure], union: ir.SetOperation) -> tuple[Step, ...]:
    reached = closure.value.columns
    arms = _union_arms(union)
    separator = next((column for column in arms if column in reached and _tag_constants(arms[column]) is not None), None)
    closures = _union_input_closures(union, arms, reached, _is_definite(closure))
    inputs = [
        step for ordinal, source, inner in zip(("first", "second"), (union.left, union.right), closures)
        for step in walk_unique(inner, _Place(f"its {ordinal} input", source.origin if source.origin.span else None))
    ]
    name = "UNION" if union.distinct else "UNION ALL"
    origin = union.origin if union.origin.span else None
    if separator is not None:
        return (Step(f"{name}: inputs separated by {quoted(separator.name)}", True, origin, steps=tuple(inputs)),)
    return (Step(
        f"{name}: no asserted column separates its inputs", False, origin, "sql", "inputs-not-separated",
        ("a column holding a different constant in each input, such as a literal tag, tells their rows apart",),
        tuple(inputs),
    ),)


def _keys(closure: Result[Closure], relation: ir.RelationExpr, place: _Place) -> Step:
    """A relation whose keys the reached columns miss: each closest minimal
    key, and what it lacks."""
    reached = closure.value.columns
    have = _requested(closure)
    missed = f"{place.subject}: {have} is not a key" if have != "()" else f"{place.subject}: none of its columns is fixed"
    if isinstance(relation, ir.NamedRelation) and relation.role is ir.RelationRole.TABLE and not relation.is_schema_complete:
        return Step(f"{place.subject}: no CREATE TABLE declares it, so its keys are unknown", False, place.origin, "declare", "undeclared-table",
                    ("declare it with CREATE TABLE, or analyze with a database connection",))
    keys = relation_keys(closure.value.relation)
    if not keys:
        hint = "declare one if it holds" if isinstance(relation, ir.NamedRelation) else "nothing below it keeps its rows apart"
        return Step(missed, False, place.origin, "declare" if isinstance(relation, ir.NamedRelation) else "sql", "no-unique-set",
                    (f"it has no Unique Set: {hint}",))
    gaps = [(key, [column for column in relation.output_columns if column in key and column not in reached]) for key in keys]
    fewest = min(len(missing) for _, missing in gaps)
    closest = [(key, missing) for key, missing in gaps if len(missing) == fewest]
    if fewest == 0:
        is_definite = _is_definite(closure)
        nullable = [column for key, _ in closest for column in relation.output_columns if column in key and not is_definite(column)]
        return Step(f"{place.subject}: {have} covers a key whose columns may be NULL", False, place.origin, "sql", "nullable-key",
                    (f"a key holds only where {listed(dict.fromkeys(nullable))} are non-null",))
    return Step(missed, False, place.origin, "sql", "missing-key-columns", tuple(
        f"closest minimal key {names(column for column in relation.output_columns if column in key)}, missing {listed(missing)}"
        for key, missing in closest
    ))


def relation_keys(relation: ir.RelationExpr) -> list[frozenset[ir.OutputColumn]]:
    """The minimal keys a relation introduces itself, over its own columns."""
    identity = RowIdentity(relation)
    keys = [
        frozenset(column for column in dependency.determinant if isinstance(column, ir.OutputColumn))
        for dependency in _functional_dependencies(relation).value
        if dependency.dependent == identity and all(isinstance(member, ir.OutputColumn) for member in dependency.determinant)
    ]
    return [key for key in dict.fromkeys(keys) if not any(other < key for other in keys)]


def _is_definite(closure: Result[Closure]) -> Callable[[Attribute], bool]:
    """`_closure`'s own test of a non-null attribute, for the closure taken."""
    relation, _, definite = closure.subjects
    assert isinstance(relation, ir.RelationExpr) and isinstance(definite, frozenset)
    return _definiteness(relation, definite)


def _requested(closure: Result[Closure]) -> str:
    """The columns the closure was taken from: those the assertion fixes in this relation."""
    _, columns, _ = closure.subjects
    assert isinstance(columns, frozenset)
    return names(column for column in closure.value.relation.output_columns if column in columns)


def deduped(steps: Iterable[Step]) -> tuple[Step, ...]:
    """`steps`, the first of each text and code."""
    shown: dict[tuple[str, str | None], Step] = {}
    for step in steps:
        shown.setdefault((step.text, step.code), step)
    return tuple(shown.values())


def names(columns: Iterable[ir.OutputColumn]) -> str:
    return f"({listed(columns)})"


def listed(columns: Iterable[ir.OutputColumn]) -> str:
    return ", ".join(shown(column) for column in columns)


def shown(column: ir.OutputColumn) -> str:
    """A column's name, or for a hidden one the expression it holds."""
    if column.name.startswith(_HIDDEN):
        return " ".join(column.origin.detail.rsplit(" AS ", 1)[0].split())
    return column.name


def brief(text: str) -> str:
    """Relation SQL on one line, its ON condition left out when long."""
    text = " ".join(text.split())
    if len(text) > _WIDTH and " ON " in text:
        text = text.split(" ON ")[0] + " ON …"
    return text if len(text) <= _WIDTH else text[:_WIDTH - 1] + "…"
