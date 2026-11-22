"""Why a Unique Set assertion is UNKNOWN: the relations it passes through,
down to the Causes that lose it (CONTEXT.md, Cause).

The walk reads the closure `unique_set` took and the analyses that closure
ran; it proves nothing of its own, so it never changes an outcome. At each
relation it asks one question, whether the asserted columns reach its Row
Identity there, and follows the inputs that decide it:

- an Alias, projection, filter, LIMIT, semi or anti join passes the question
  to its input; a CTE or view is a Step of its own, over its body;
- a join keeps its left input's Unique Sets when it is many-to-one (its right
  input's when one-to-many); otherwise the join is a Cause, given with its
  Unproved Join Reason and the key its matched input misses;
- a UNION needs a column that separates its inputs and each input unique;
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
from sqlassert.rules.equality import _constant_value, _typed_arms
from sqlassert.rules.join_cardinality import UnprovedJoin, many_to_one_join, one_to_many_join, unproved_join
from sqlassert.rules.nullability import Padding, _null_sources, non_null_column
from sqlassert.rules.uniqueness import _closure, _definite, _distinct_tags, _functional_dependencies, _padded_with

# Who can act on each Unproved Join Reason. A cascade is no Cause of its own:
# the walk follows it to the join or relation below that is.
_JOIN_TAGS: dict[str, CauseTag] = {
    "unsupported": "sqlassert", "unresolved-key": "sqlassert", "untyped-key": "sqlassert", "expression-key": "sqlassert",
    "unconstrained": "sql", "partial-key": "sql", "undeclared-key": "declare",
}

# The longest relation text shown before it is shortened.
_WIDTH = 80


@dataclass(frozen=True)
class _Place:
    """How the relation being walked is named, and where it is written."""

    subject: str
    origin: Origin | None = None


def explain_unique_set(columns: frozenset[ir.OutputColumn], non_null: bool) -> Step | None:
    """Why `columns` is not proved a Unique Set (a Non-Null one when
    `non_null`): a Step for the asserted relation over the relations the
    explanation follows. None when no Cause is found, so the caller falls back
    to the proof itself. Runs inside an analysis session."""
    program = current_arena().program
    relation = program.relation_of(columns)
    if relation is None:
        return None
    label = next((site.label for site, node in program.attachment_sites if node is relation), None)
    place = _Place("the final SELECT" if label in (None, "Root Select") else label)
    closure = _closure(relation, frozenset(columns), frozenset(columns))
    unique = RowIdentity(relation) in closure.value.columns
    steps = () if unique else _walk(closure, place)
    nullable = tuple(_nullable(column) for column in relation.output_columns if column in columns and non_null and not non_null_column(column).value)
    named = _names(column for column in relation.output_columns if column in columns)
    top = Step(f"{place.subject}: {'unique' if unique else 'not unique'} on {named}", unique, None, steps=(*steps, *nullable))
    return top if top.causes() else None


def _walk(closure: Result[Closure], place: _Place) -> tuple[Step, ...]:
    """Steps saying why the closure misses its relation's Row Identity, or one
    PROVED Step when it reaches it."""
    relation = closure.value.relation.closed
    match relation:
        case ir.Alias():
            place = _alias_place(relation)
        case ir.NamedRelation(body=ir.RelationExpr()):
            place = _named_place(relation)
        case _:
            pass  # Named by the relation that reads it.
    if RowIdentity(closure.value.relation) in closure.value.columns:
        return (Step(f"{place.subject}: unique on {_requested(closure)}", True, place.origin),)
    match relation:
        case ir.Alias(source=source):
            return _follow(closure, source, place)
        case ir.NamedRelation(body=ir.RelationExpr() as body):
            inner = _follow(closure, body, place)
            return (Step(f"{place.subject}: not unique on {_requested(closure)}", False, place.origin, steps=inner),)
        case ir.Project(input=source) | ir.Filter(input=source) | ir.Limit(input=source) | ir.Join(kind="semi" | "anti", left=source):
            return _follow(closure, source, place)
        case ir.Join():
            return _join(closure, relation, place)
        case ir.SetOperation(operator="union"):
            return _union(closure, relation, place)
        case ir.OpaqueRelation():
            construct = dict((id(node), name) for node, name in current_arena().program.unsupported).get(id(relation))
            return (Step(f"{place.subject}: its rows are not modelled", False, place.origin, "sqlassert", "unsupported",
                         (f"{construct} is not supported by sqlassert yet",) if construct else ()),)
        case _:
            return (_keys(closure, relation, place),)


def _follow(closure: Result[Closure], source: ir.RelationExpr, place: _Place) -> tuple[Step, ...]:
    """The walk of the closure the relation took in `source`."""
    inner = _input(closure, source)
    if inner is None:
        return (Step(f"{place.subject}: sqlassert does not follow the asserted columns into it", False, place.origin, "sqlassert", "not-followed"),)
    return _walk(inner, place)


def _input(closure: Result[Closure], source: ir.RelationExpr) -> Result[Closure] | None:
    return next((inner for inner in closure.value.inputs if inner.value.relation is source), None)


def _alias_place(alias: ir.Alias) -> _Place:
    """A table is named as it is read (`accounts AS a`), a derived table by
    its alias; a CTE or view names itself."""
    match alias.source.closed:
        case ir.NamedRelation(body=None):
            return _Place(_brief(alias.origin.detail), alias.origin)
        case ir.NamedRelation() as named:
            return _named_place(named)
        case _:
            return _Place(f"subquery {alias.name}", alias.origin)


def _named_place(relation: ir.NamedRelation) -> _Place:
    """A CTE or view, named where it is defined."""
    kind = "CTE" if relation.role is ir.RelationRole.CTE else relation.role.value
    return _Place(f"{kind} {relation.name}", relation.origin)


def _join(closure: Result[Closure], join: ir.Join, place: _Place) -> tuple[Step, ...]:
    reached = closure.value.columns
    subject = _brief(join.origin.detail)
    if many_to_one_join(join).value:
        return (*_side(closure, join.left, place), Step(f"{subject}: many-to-one", True, join.origin))
    if one_to_many_join(join).value:
        return (*_side(closure, join.right, place), Step(f"{subject}: one-to-many", True, join.origin))
    reason = unproved_join(join) or UnprovedJoin("unsupported")
    details: list[str] = []
    nested: list[Step] = []
    if RowIdentity(join.right) not in reached and (right := _input(closure, join.right)) is not None:
        for step in _walk(right, _right_place(join)):
            # A table the join matches: its key gap is the join's own detail.
            if step.tag is not None and not step.steps and step.code in {"missing-key-columns", "no-unique-set", "nullable-key"}:
                details.extend((step.text, *step.details))
            else:
                nested.append(step)
    if reason.construct is not None:
        details.append(f"{reason.construct} is not supported by sqlassert yet")
    code = reason.reason if reason.detail is None else f"{reason.reason} ({reason.detail})"
    tag = _JOIN_TAGS.get(reason.detail or "", _JOIN_TAGS.get(reason.reason))
    verb = "is not many-to-one" if join.kind in {"left", "inner"} else "repeats rows of both inputs"
    step = Step(f"{subject} {verb}", False, join.origin, tag, code, tuple(details), tuple(nested))
    left = () if RowIdentity(join.left) in reached else _side(closure, join.left, place)
    return (*left, step)


def _side(closure: Result[Closure], side: ir.RelationExpr, place: _Place) -> tuple[Step, ...]:
    """The walk into one input of a join; nothing when its rows are told apart."""
    if RowIdentity(side) in closure.value.columns:
        return ()
    return _follow(closure, side, place)


def _right_place(join: ir.Join) -> _Place:
    source = join.right.closed
    if isinstance(source, ir.Alias):
        return _alias_place(source)
    return _Place("its right input", join.origin)


def _union(closure: Result[Closure], union: ir.SetOperation, place: _Place) -> tuple[Step, ...]:
    reached = closure.value.columns
    is_definite = _definiteness(closure)
    arms = {column: pair for column in union.output_columns if (pair := _typed_arms(union, column)) is not None}
    determined = [column for column in arms if column in reached]
    separator = next((column for column in determined if _separates(arms[column])), None)
    inputs: list[Step] = []
    for side, source in enumerate((union.left, union.right)):
        inner = _closure(
            source, frozenset(arms[column][side] for column in determined),
            frozenset(arms[column][side] for column in determined if is_definite(column)),
        )
        inputs.extend(_walk(inner, _Place("the first input" if side == 0 else "the second input")))
    name = "UNION" if union.distinct else "UNION ALL"
    if separator is not None:
        return (Step(f"{name}: inputs separated by {quoted(separator.name)}", True, None, steps=tuple(inputs)),)
    return (Step(
        f"{name}: no asserted column separates its inputs", False, None, "sql", "inputs-not-separated",
        ("a column holding a different constant in each input, such as a literal tag, tells their rows apart",),
        tuple(inputs),
    ),)


def _separates(arms: tuple[ir.OutputColumn, ir.OutputColumn]) -> bool:
    """Whether a UNION column is a constant different in each input, as
    `_separated_inputs` requires."""
    first, second = (_constant_value(arm) for arm in arms)
    return first.value is not None and second.value is not None and _distinct_tags(arms, first.value[0], second.value[0])


def _keys(closure: Result[Closure], relation: ir.RelationExpr, place: _Place) -> Step:
    """A relation whose keys the reached columns miss: each closest minimal
    key, and what it lacks."""
    reached = closure.value.columns
    have = _requested(closure)
    missed = f"{place.subject}: {have} is not a key" if have != "()" else f"{place.subject}: none of its columns is fixed"
    identity = RowIdentity(closure.value.relation)
    keys = [
        dependency.determinant for dependency in _functional_dependencies(closure.value.relation).value
        if dependency.dependent == identity and all(isinstance(member, ir.OutputColumn) for member in dependency.determinant)
    ]
    keys = [key for key in dict.fromkeys(keys) if not any(other < key for other in keys)]
    if not keys:
        return Step(missed, False, place.origin, "declare", "no-unique-set",
                    ("it has no Unique Set: declare one if it holds",))
    gaps = [(key, [column for column in relation.output_columns if column in key and column not in reached]) for key in keys]
    fewest = min(len(missing) for _, missing in gaps)
    closest = [(key, missing) for key, missing in gaps if len(missing) == fewest]
    if fewest == 0:
        is_definite = _definiteness(closure)
        nullable = [column for key, _ in closest for column in relation.output_columns if column in key and not is_definite(column)]
        return Step(f"{place.subject}: {have} covers a key whose columns may be NULL", False, place.origin, "sql", "nullable-key",
                    (f"a key holds only where {_listed(dict.fromkeys(nullable))} are non-null",))
    return Step(missed, False, place.origin, "sql", "missing-key-columns", tuple(
        f"closest minimal key {_names(column for column in relation.output_columns if column in key)}, missing {_listed(missing)}"
        for key, missing in closest
    ))


def _nullable(column: ir.OutputColumn) -> Step:
    """Why an asserted column of a Non-Null Unique Set may be NULL."""
    paddings = [source for source in _null_sources(column).value if isinstance(source, Padding)]
    if paddings:
        return Step(f"{quoted(column.name)} may be NULL", False, None, "sql", "nullable", tuple(
            f"{_brief(padding.join.origin.detail)} pads it" for padding in paddings
        ))
    return Step(f"{quoted(column.name)} may be NULL", False, None, "declare", "nullable",
                ("its source column is nullable: declare it NOT NULL if it holds",))


def _definiteness(closure: Result[Closure]) -> Callable[[Attribute], bool]:
    """`_closure`'s own test of a non-null attribute, for the closure taken."""
    relation, _, definite = closure.subjects
    assert isinstance(relation, ir.RelationExpr) and isinstance(definite, frozenset)
    return lambda attribute: attribute in definite or _definite(relation, attribute) or _padded_with(relation, attribute, definite)


def _requested(closure: Result[Closure]) -> str:
    """The columns the closure was taken from: those the assertion fixes in this relation."""
    _, columns, _ = closure.subjects
    assert isinstance(columns, frozenset)
    return _names(column for column in closure.value.relation.output_columns if column in columns)


def _names(columns: Iterable[ir.OutputColumn]) -> str:
    return f"({_listed(columns)})"


def _listed(columns: Iterable[ir.OutputColumn]) -> str:
    return ", ".join(column.name for column in columns)


def _brief(text: str) -> str:
    """Relation SQL on one line, its ON condition left out when long."""
    text = " ".join(text.split())
    if len(text) > _WIDTH and " ON " in text:
        text = text.split(" ON ")[0] + " ON …"
    return text if len(text) <= _WIDTH else text[:_WIDTH - 1] + "…"

