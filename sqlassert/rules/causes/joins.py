"""Why a Join Cardinality or Exactly One Join assertion is UNKNOWN.

A join matches each row of one input at most once in `matched` when the
columns its ON binds in `matched` are a Unique Set of it: the Unique Set walk,
started at `matched` from those columns, finds what it lacks. The join is
the Cause, with its Unproved Join Reason in that direction, unless the walk
finds one below. An Exactly One Join also needs at least one match (the
Referential Coverage walk) and non-null left columns (the Null Source walk).
"""

from __future__ import annotations

from sqlassert import ir
from sqlassert import properties as props
from sqlassert.reporting import Step
from sqlassert.rules.causes.unique import _Place, brief, join_cause, side_place, walk_unique
from sqlassert.rules.join_cardinality import Side, _bound_columns, many_to_one_join, one_to_many_join
from sqlassert.rules.uniqueness import _closure



def explain_join(property: props.ManyToOneJoin | props.OneToManyJoin | props.OneToOneJoin | props.UniqueJoin | props.ExactlyOneJoin) -> Step | None:
    join = property.join
    match property:
        case props.ManyToOneJoin():
            marker, steps = "MANY TO ONE", at_most_one(join, ("right",))
        case props.OneToManyJoin():
            marker, steps = "ONE TO MANY", at_most_one(join, ("left",))
        case props.OneToOneJoin():
            # Both directions are needed: each that fails says why.
            marker, steps = "ONE TO ONE", at_most_one(join, ("right", "left"))
        case props.UniqueJoin():
            # Either direction would do: each says why it fails.
            marker, steps = "UNIQUE", at_most_one(join, ("right", "left"))
        case props.ExactlyOneJoin():
            marker, steps = "EXACTLY ONE", exactly_one(join)
    top = Step(f"{brief(join.origin.detail)}: {marker} is not proved", False, None, steps=steps)
    return top if top.causes() else None


def at_most_one(join: ir.Join, directions: tuple[Side, ...]) -> tuple[Step, ...]:
    """For each direction not proved, why a row of the other input may match
    several rows of that input."""
    steps = []
    for matched in directions:
        if (many_to_one_join(join) if matched == "right" else one_to_many_join(join)).value:
            continue
        side = join.right if matched == "right" else join.left
        if join.lateral and matched == "right":
            steps.append(Step(f"{brief(join.origin.detail)} repeats each row of its left input once per row it returns", False, join.origin, "sql", "table-function"))
            continue
        bound = _bound_columns(join, matched).value
        closure = _closure(side, frozenset(bound.columns), frozenset(bound.definite))
        steps.append(join_cause(join, matched, walk_unique(closure, side_place(side, join))))
    return tuple(steps)


def exactly_one(join: ir.Join) -> tuple[Step, ...]:
    """At most one match, at least one, and non-null left columns: each that fails."""
    from sqlassert.rules.causes.coverage import at_least_one
    from sqlassert.rules.causes.nulls import null_causes
    from sqlassert.rules.exactly_one import _cross_equalities

    if join.kind == "anti":
        return (Step(f"{brief(join.origin.detail)}: an anti join drops the rows it matches", False, join.origin, "sql", "anti-join"),)
    steps = list(at_most_one(join, ("right",)))
    steps.extend(at_least_one(join))
    pairs, _ = _cross_equalities(join)
    lefts = frozenset(left for left, _ in pairs)
    nullable = null_causes(lefts, _Place(brief(join.origin.detail), join.origin))
    if nullable:
        steps.append(Step("a NULL left value matches no row", False, None, steps=nullable))
    return tuple(steps)
