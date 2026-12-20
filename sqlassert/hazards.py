"""Hazard suggestions: results the SQL leaves unspecified, from the Kossmann et al. 2022 triage (issue 15).

A Hazard is not a rewrite: the SQL may be what its author meant. It names a
place where the result depends on something the SQL does not pin down, and
the proof that would have pinned it, which failed:

- `LIMIT` or `OFFSET` whose `ORDER BY` does not strictly determine every
  selected column (or that has no `ORDER BY`): rows tied on the sort keys come
  in an arbitrary order, so which rows are kept may change from run to run
  (Kossmann's "unstable sorting", read the other way round).
- An aggregate over a join that can repeat the rows its argument comes from
  (issues 41, 85): a Possibly Inflated Aggregate when the join is not proved
  to be a Unique Join, an Inflated Aggregate when it is proved one to many
  and the argument is on the side with one row per key. Every
  aggregate counts, `min` and `max` included: the join is wrong either way.
  `count(*)` has no argument, so only a join not proved unique inflates it.
  Silent when the input whose rows are repeated has no known Unique Set.
- A Lossy Comparison: an equality (`=`, `<>`, `IS [NOT] DISTINCT FROM`, an
  IN list or subquery) that is not an `exact_comparison`
  (`rules/value_typing.py`), because a float is on either side, whatever the
  other side is (a column, an expression or a literal: floats round, and a
  BIGINT beside a DOUBLE rounds too, so exact equality is wrong; which values
  a float holds exactly is no rule to rely on), or because text, a string
  literal included, is compared with a number or, for text that is not a
  literal, with any other known type: the text is cast, so different strings
  may match one value (`'01'` and `'1'` both equal 1), and no cardinality is
  proved across it. Write the cast explicitly. The same in every dialect
  (ADR 0007): where the engine raises on the cast instead, the SQL is wrong
  either way. In a join's ON, a WHERE or HAVING, and the correlation of an IN
  or EXISTS subquery (its semi or anti join). Silent for an ordering (`<`,
  `>`), text against an operand whose type is unknown, and a string literal
  beside a date, time or timestamp, which SQL has no other way to write.
- A scalar subquery not proved to return at most one row (issue 38): more
  than one is a runtime error. Uncorrelated, its body must have at most one
  row; correlated, the columns its WHERE binds must reach its Row Identity.
- A query that can never return a row: a `NOT EXISTS` every row has a match
  for (a foreign key's orphan check), a `WHERE x IS NULL` on a column proved
  non-null (the `LEFT JOIN ... IS NULL` form of it), an `EXCEPT` whose left
  rows all appear on the right. Whether the key is enforced is not asked:
  sqlassert trusts every declared constraint (ADR 0012).
- A CASE (or IF) whose results have different declared types: the engine
  casts them to a common type, and the cast may lose what told values apart
  (`'01'` and `'1'` both become 1). Integer types only widen. A result whose
  type is not known (a numeric literal, an expression) is left out.
- A GROUP BY key the Select does not return, when the keys it returns do not
  determine it: output rows told apart only by a value not shown look like
  duplicates. Silent for the values of an IN, EXISTS or scalar subquery.
- A strange construct, one the SQL standard rejects or that no author means,
  which sqlassert lowers opaque or as a row subset: a star in a GROUP BY
  select (the star selects columns that are neither grouped nor aggregated;
  whatever the star selects and DuckDB's `GROUP BY ALL` included), a QUALIFY
  beside an aggregate without GROUP BY (it keeps or drops the one result
  row), and a constant PARTITION BY key in any window of the Select, in its
  list, QUALIFY or ORDER BY (a literal is one partition). Read from the
  syntax, so they are reported wherever the Select is, with no proof to fail.
- A name a Select outputs more than once (`SELECT *, 1 AS w` over a table
  with a column `w`), when its output columns are all known: a reference by
  the name reads only the first, and the engine renames the others (DuckDB's
  `w_1`) or rejects them. Read from the lowered output columns, for every
  reachable Select whose rows are read (not an IN, EXISTS or scalar
  subquery's): the root's names reach its consumer, a derived table's are
  renamed. A star that cannot be expanded leaves the names unknown, and the
  Select is left alone.

The last operand of a set operation ends where the whole query does, so it has
no Attachment Site of its own: its select-level Hazards (all of the above that
are read from one Select) are reported at the query's site, with the message
starting "in the last operand of UNION ALL:" (its operator). A parenthesised
operand has a site and reports there.

A hazard is reported only when sqlassert sees the whole Select Expression; an
`ORDER BY` key it cannot map to a selected column keeps it silent.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from enum import Enum
from typing import ClassVar

from sqlglot import exp

from sqlassert.diagnostics import quoted, quoted_all
from sqlassert import ir
from sqlassert.ir.convert import IrConversionResult
from sqlassert.ir.convert.aggregation import HIDDEN_GROUPING
from sqlassert.ir.convert.shared import _projection_star
from sqlassert.ir.convert.windows import _aggregates, _constant_partition_keys
from sqlassert.rewrites import SuggestType
from sqlassert.provenance import AttachmentSite
from sqlassert.python_engine import Arena, Result
from sqlassert.rules.value_typing import _identity_comparison, exact_comparison, scalar_typing
from sqlassert.rules.join_cardinality import _at_most_one_match, many_to_one_join, one_to_many_join, unique_join
from sqlassert.properties import NonNullColumn, NonNullColumns, ReferentialCoverage
from sqlassert.rules.exactly_one import _cross_equalities
from sqlassert.rules.uniqueness import _closure, _reaches_row_identity, minimal_keys
from sqlassert.sql_parse import assertion_span


class Concern(Enum):
    ARBITRARY_LIMIT = "Arbitrary LIMIT"
    POSSIBLY_INFLATED_AGGREGATE = "Possibly inflated aggregate"
    INFLATED_AGGREGATE = "Inflated aggregate"
    SCALAR_SUBQUERY = "Scalar subquery"
    LOSSY_COMPARISON = "Lossy comparison"
    ALWAYS_EMPTY = "Always empty"
    MANY_TO_MANY = "Many-to-many join"
    UNSELECTED_GROUPING = "Grouping key not selected"
    MIXED_CASE = "Mixed CASE types"
    STAR_IN_GROUPING = "Star with GROUP BY"
    QUALIFY_BESIDE_AGGREGATE = "QUALIFY beside an aggregate"
    CONSTANT_PARTITION = "Constant partition key"
    DUPLICATE_OUTPUT_NAME = "Duplicate output name"


@dataclass(frozen=True)
class Hazard:
    """A place whose result the SQL leaves unspecified, with the failed proof."""

    site: AttachmentSite
    concern: Concern
    message: str
    evidence: Result
    suggest_type: ClassVar[SuggestType] = SuggestType.HAZARD


def hazards(
    conversion: IrConversionResult, arena: Arena, wanted: Callable[[AttachmentSite], bool] = lambda site: True,
) -> list[Hazard]:
    """Every Hazard in `conversion`'s Program at a site `wanted` accepts, in source order. `arena` must be active."""
    program, syntax = conversion.program, conversion.syntax
    compared: set[ir.ScalarExpr] = set()  # Comparisons already checked for a lossy comparison.
    reachable = set(program.nodes())
    found: list[Hazard] = []
    join_labels = {relation: site.label for site, relation in program.attachment_sites if isinstance(relation, ir.Join)}
    deduplicated = _deduplicated_joins(program)

    def select_hazards(site: AttachmentSite, relation: ir.RelationExpr | ir.SimpleCase, node: exp.Join | exp.Select | None) -> list[Hazard]:
        """The Hazards of the Select `node`, whose relation is `relation` and whose site is `site`."""
        found: list[Hazard] = []
        aggregate = relation.input if isinstance(relation, ir.Limit) else relation
        grouped = _grouped(aggregate)
        if grouped is not None and grouped in reachable:
            found.extend(_inflated_aggregates(site, grouped, join_labels))
            if site.trailing and isinstance(node, exp.Select) and _rows_are_read(node) and not _has_star(node):
                found.extend(_unselected_grouping(site, grouped))  # A star may select the key.
        if site.trailing and aggregate in reachable and isinstance(node, exp.Select):
            found.extend(_strange_constructs(site, node))
            if not isinstance(aggregate, ir.SimpleCase) and _rows_are_read(node):
                found.extend(_duplicate_output_names(site, aggregate, node, program))
        if site.trailing and aggregate in reachable and not isinstance(aggregate, ir.SimpleCase):
            found.extend(_always_empty(site, aggregate, arena))
            found.extend(_lossy_comparisons(site, _filter_conjuncts(aggregate), compared))
        return found

    for site, relation in program.attachment_sites:
        if not wanted(site):
            continue
        node = syntax.get(site)
        aggregate = relation.input if isinstance(relation, ir.Limit) else relation
        if isinstance(relation, ir.Limit) and relation in reachable and isinstance(node, exp.Select):
            found.extend(_arbitrary_limit(site, relation, conversion.sort_keys.get(site)))
        if isinstance(relation, ir.Join) and relation in reachable and not site.trailing:
            found.extend(_lossy_comparisons(site, relation.conjuncts, compared))
            if isinstance(node, exp.Join) and assertion_span(node) is None and relation not in deduplicated:
                found.extend(_many_to_many(site, relation))
        if not isinstance(aggregate, ir.SetOperation):  # The Select at a set operation's end is its last operand: below.
            found.extend(select_hazards(site, relation, node))
    for site, operand, operator in conversion.last_operands:
        if wanted(site):
            found.extend(
                replace(hazard, message=f"in the last operand of {operator}: {hazard.message}")
                for hazard in select_hazards(site, operand, syntax.get(site))
            )
    for site, operation in conversion.set_operations:
        if operation in reachable and wanted(site) and operation.operator == "except":
            found.extend(_empty_except(site, operation, arena))
    for site, mixed in conversion.mixed_cases:
        if wanted(site):
            message = f"{mixed}: the engine casts the results to a common type, which may lose what told values apart; cast each result explicitly"
            found.append(Hazard(site, Concern.MIXED_CASE, message, Result(False, "The results of a CASE have different types")))
    for site, join in conversion.scalar_subqueries:
        if join in reachable and wanted(site):
            found.extend(_scalar_subquery(site, join))
    return sorted(found, key=lambda item: item.site.offset)


def _grouped(relation: ir.RelationExpr | ir.SimpleCase) -> ir.Aggregate | None:
    """The Aggregate of a grouped Select, under its HAVING (a Filter) and the
    Project that drops grouping keys it does not select."""
    if isinstance(relation, ir.Project) and isinstance(relation.input, ir.Aggregate | ir.Filter):
        relation = relation.input
    if isinstance(relation, ir.Filter) and isinstance(relation.input, ir.Aggregate):
        relation = relation.input
    return relation if isinstance(relation, ir.Aggregate) else None


def _rows_are_read(select: exp.Select) -> bool:
    """Whether `select`'s rows are a result, read as rows: not the values of
    an IN, EXISTS or scalar subquery, where equal rows are no surprise."""
    if select.find_ancestor(exp.In, exp.Exists) is not None:
        return False
    subquery = select.find_ancestor(exp.Subquery)
    while subquery is not None and isinstance(subquery.parent, exp.SetOperation):
        subquery = subquery.find_ancestor(exp.Subquery)  # A parenthesised operand: its rows are the set operation's.
    return subquery is None or isinstance(subquery.parent, exp.From | exp.Join)


def _has_star(select: exp.Select) -> bool:
    return any(_projection_star(item) is not None for item in select.expressions)


def _strange_constructs(site: AttachmentSite, select: exp.Select) -> list[Hazard]:
    """The constructs `select` is written with that are odd whatever the
    schema: a star beside GROUP BY, a QUALIFY beside an aggregate without
    GROUP BY, and a constant PARTITION BY key in a window of any clause.
    Each is read from the syntax."""
    found: list[Hazard] = []
    group, qualify = select.args.get("group"), select.args.get("qualify")
    if isinstance(group, exp.Group) and _has_star(select):
        message = (
            "SELECT * with GROUP BY selects every column, and the SQL standard rejects any that is neither grouped nor aggregated. "
            "This is probably a mistake: list the grouped columns and the aggregates instead of the star"
        )
        found.append(Hazard(site, Concern.STAR_IN_GROUPING, message, Result(True, "a star is selected beside GROUP BY")))
    if isinstance(qualify, exp.Qualify) and group is None and _aggregates(select):
        message = (
            "QUALIFY beside an aggregate without GROUP BY filters the one row the aggregate returns, keeping it or dropping it. "
            "This is probably a mistake: filter it with HAVING, or GROUP BY a key to rank the groups"
        )
        found.append(Hazard(site, Concern.QUALIFY_BESIDE_AGGREGATE, message, Result(True, "QUALIFY filters the one row of a scalar aggregate")))
    for key in _constant_partition_keys(select, select):
        message = (
            f"PARTITION BY {key.sql()} is a constant, so every row is in one partition and the window partitions nothing. "
            "This is probably a mistake: partition by a column, or drop PARTITION BY"
        )
        found.append(Hazard(site, Concern.CONSTANT_PARTITION, message, Result(True, "a window partitions by a constant")))
    return found


def _duplicate_output_names(site: AttachmentSite, relation: ir.RelationExpr, select: exp.Select, program: ir.Program) -> list[Hazard]:
    """The names `select` outputs more than once, when its output columns are
    all known: a star left as one `*` column (its input's columns are unknown,
    or it is beside GROUP BY) leaves them unknown, and no name is reported.
    A later reference by that name reads only the first, best effort, as the
    engine's renamed repeats do (DuckDB's `w_1`; `ir/names.py`). A repeat
    that a star only carries on from a relation that already repeats the
    name was reported there, so a name is reported only where some column of
    it is new. `*` is no name: it is the
    column a star or `count(*)` is written as, and the engine names it itself."""
    if not relation.is_schema_complete or (_has_star(select) and any(column.name == "*" for column in relation.output_columns)):
        return []
    if isinstance(relation, ir.Alias):
        return []  # A bare star over a derived table outputs its names: a repeat is its select's to report.
    if not _names_read(select):
        return []
    named = [column for column in relation.output_columns if column.name and column.name != "*"]
    counts = Counter(column.name.lower() for column in named)
    repeated = tuple(column for column in named if counts[column.name.lower()] > 1)
    new = {column.name.lower() for column in repeated if not _carried_repeat(column, program)}
    repeated = tuple(column for column in repeated if column.name.lower() in new)
    names = list({column.name.lower(): column.name for column in reversed(repeated)}.values())[::-1]  # Each once, as first written.
    if not names:
        return []
    subject = f"name {quoted(names[0])}" if len(names) == 1 else f"names {quoted_all(names)}"
    message = (
        f"this SELECT outputs {subject} more than once: a reference by {'that name' if len(names) == 1 else 'those names'} reads only the first, "
        "and the engine renames the others (DuckDB appends _1, _2, ...) or rejects them. Alias each output column with a name of its own"
    )
    return [Hazard(site, Concern.DUPLICATE_OUTPUT_NAME, message, Result(True, "an output name repeats", repeated))]


def _carried_repeat(column: ir.OutputColumn, program: ir.Program) -> bool:
    """Whether `column` passes on, under its name and through pass-through
    stages, a column of a derived table that repeats that name."""
    name = column.name.lower()
    while isinstance(reference := column.scalar_expr, ir.ColumnRef) and reference.column.name.lower() == name:
        column = reference.column
        parent = program.column_to_parent_relation_index.get(column)
        if isinstance(parent, ir.Alias):
            return sum(other.name.lower() == name for other in parent.output_columns) > 1
    return False


def _names_read(select: exp.Select) -> bool:
    """Whether anything reads `select`'s output names. A positional set
    operation (UNION, EXCEPT, INTERSECT) takes its names from its first
    operand and pairs the others by position, so a later operand's names are
    never read; `BY NAME` pairs them by name, so every operand's are."""
    node: exp.Expr = select
    while True:
        parent = node.parent
        while isinstance(parent, exp.Subquery | exp.Paren):
            node, parent = parent, parent.parent
        if not isinstance(parent, exp.SetOperation):
            return True
        if parent.expression is node and not parent.args.get("by_name"):
            return False
        node = parent


def _unselected_grouping(site: AttachmentSite, aggregate: ir.Aggregate) -> list[Hazard]:
    """GROUP BY keys the Select does not return, when the keys it returns do
    not determine them: two output rows may then be equal, told apart only by
    a value not shown. Rarely what the author meant."""
    hidden = [column for column in aggregate.grouping_outputs if column.name.startswith(HIDDEN_GROUPING)]
    if not hidden:
        return []
    shown = frozenset(column for column in aggregate.grouping_outputs if column not in hidden)
    if _reaches_row_identity(_closure(aggregate, shown, frozenset())).value:
        return []
    names = quoted_all(column.scalar_expr.origin.detail for column in hidden)
    terms, verb, pronoun = ("term", "does", "it") if len(hidden) == 1 else ("terms", "do", "them")
    message = (
        f"GROUP BY {terms} {names} {verb} not appear in SELECT. This is probably a mistake: "
        f"select {pronoun}, or drop {pronoun} from GROUP BY"
    )
    return [Hazard(site, Concern.UNSELECTED_GROUPING, message, Result(True, "a grouping key is not selected", tuple(hidden)))]


def _always_empty(site: AttachmentSite, relation: ir.RelationExpr, arena: Arena) -> list[Hazard]:
    """A filter of this Select that keeps no row: an anti join every row
    matches, or `x IS NULL` on a non-null x. A scalar aggregate still returns
    its one row, so the walk stops there."""
    while True:
        match relation:
            case ir.Aggregate(grouping_outputs=()):
                return []
            case ir.Project(input=source) | ir.Aggregate(input=source) | ir.Distinct(input=source) | ir.QualifyByPartition(input=source) | ir.Join(kind="semi", left=source):
                relation = source
            case ir.Join(kind="anti", left=source):
                proof = _every_row_matches(relation, arena)
                if proof.value:
                    message = (
                        "every row has a match in its NOT EXISTS subquery, which therefore removes every row: this "
                        "query never returns one (an orphan check a foreign key already guarantees)"
                    )
                    return [Hazard(site, Concern.ALWAYS_EMPTY, message, proof)]
                relation = source
            case ir.Filter(input=source):
                for conjunct in relation.conjuncts:
                    match conjunct:
                        case ir.IsNull(operand=ir.ColumnRef(column=column)):
                            proof = arena.prove(NonNullColumn(column=column))
                            if proof.value:
                                message = f"{conjunct.origin.detail} is never TRUE ({quoted(column.name)} is never NULL), so this query never returns a row"
                                return [Hazard(site, Concern.ALWAYS_EMPTY, message, proof)]
                        case _:
                            pass
                relation = source
            case _:
                return []


def _every_row_matches(join: ir.Join, arena: Arena) -> Result[bool]:
    """Every left row of `join` has a right row its ON holds on: ON is only
    equalities between the inputs, the left columns are non-null and covered
    by the right ones (the at-least-one half of an Exactly One Join)."""
    pairs, others = _cross_equalities(join)
    if not pairs or others:
        return Result(False, "Only an ON of equalities between the inputs is known to match", (join,), kind="unknown")
    lefts, rights = tuple(left for left, _ in pairs), tuple(right for _, right in pairs)
    return arena.prove(ReferentialCoverage(columns=lefts, referenced_columns=rights)) & arena.prove(NonNullColumns(columns=frozenset(lefts)))


def _empty_except(site: AttachmentSite, operation: ir.SetOperation, arena: Arena) -> list[Hazard]:
    """`A EXCEPT B` where every row of A, non-null, appears in B."""
    left, right = operation.left.output_columns, operation.right.output_columns
    if not operation.distinct or operation.unpaired or len(left) != len(right):
        return []
    proof = arena.prove(ReferentialCoverage(columns=left, referenced_columns=right)) & arena.prove(NonNullColumns(columns=frozenset(left)))
    if not proof.value:
        return []
    message = "every row of the left input appears in the right one, so this EXCEPT never returns a row"
    return [Hazard(site, Concern.ALWAYS_EMPTY, message, proof)]


def _many_to_many(site: AttachmentSite, join: ir.Join) -> list[Hazard]:
    """A join with no marker that is not proved to repeat rows of at most one
    input, both of whose inputs have a known Unique Set: it may repeat rows of
    both. A many-to-many join is rare on purpose; an explicit CROSS JOIN is
    one, so it is left alone, and a marker leaves the cardinality to `check`."""
    if join.kind in ("semi", "anti", "cross"):
        return []
    proof = unique_join(join)
    if proof.value or not (_has_unique_set(join.left) and _has_unique_set(join.right)):
        return []
    if _equates_a_key(join, join.left, join.right) or _equates_a_key(join, join.right, join.left):
        return []  # A join on a key whose column types are unknown: a missing fact, not a hazard.
    message = (
        "this join is not proved to repeat rows of only one input: it may be many to many, repeating rows of both. "
        "Join on a key of one input, or write the join marker you expect (/**ASSERT MANY TO ONE**/, ...) for check to prove"
    )
    return [Hazard(site, Concern.MANY_TO_MANY, message, proof)]


def _deduplicated_joins(program: ir.Program) -> set[ir.Join]:
    """The joins in the FROM of a Select whose DISTINCT or GROUP BY merges
    the rows they repeat: repeats never reach its result, and what they do to
    an aggregate is an Inflated Aggregate hazard of its own."""
    found: set[ir.Join] = set()
    for site, relation in program.attachment_sites:
        stage = relation.input if isinstance(relation, ir.Limit) else relation
        if not site.trailing or not isinstance(stage, ir.Distinct | ir.Aggregate):
            continue
        pending = [stage.input]
        while pending:
            match pending.pop():
                case ir.Join(left=left, right=right) as join:
                    found.add(join)
                    pending += [left, right]
                case ir.Filter(input=source):
                    pending.append(source)
                case _:
                    pass
    return found


def _equates_a_key(join: ir.Join, side: ir.RelationExpr, other: ir.RelationExpr) -> bool:
    """Whether ON equates every column of a known key of `side` with a value
    of the other input's row (a column, an expression of its columns such as
    a FULL JOIN chain's `coalesce(a.k, b.k)`, or a constant), whatever their
    types: the join is on that key, and only an unknown type or an
    expression kept the proof from binding it."""
    equated: set[ir.OutputColumn] = set()
    for conjunct in join.conjuncts:
        if not isinstance(conjunct, ir.Equality):
            continue
        for mine, theirs in ((conjunct.left, conjunct.right), (conjunct.right, conjunct.left)):
            inputs = ir.determinants(theirs)
            if isinstance(mine, ir.ColumnRef) and mine.column in side.output_columns and inputs is not None and (
                set(inputs) <= set(other.output_columns)
            ):
                equated.add(mine.column)
    # They hold a key exactly when they determine the row, however wide the key.
    return bool(equated) and _reaches_row_identity(_closure(side, frozenset(equated), frozenset(equated))).value


def _filter_conjuncts(relation: ir.RelationExpr) -> list[ir.ScalarExpr]:
    """The conjuncts of a Select's WHERE and HAVING, and of the semi and anti
    joins its IN and EXISTS subqueries are, from its result down to its FROM."""
    found: list[ir.ScalarExpr] = []
    while True:
        match relation:
            case ir.Project(input=source) | ir.Aggregate(input=source) | ir.Distinct(input=source) | ir.QualifyByPartition(input=source):
                relation = source
            case ir.Filter(input=source):
                found.extend(relation.conjuncts)
                relation = source
            case ir.Join(kind="semi" | "anti", left=source):
                found.extend(relation.conjuncts)
                relation = source
            case _:
                return found


# Call names that compare for equality, as their operands' values.
_EQUALITY_CALLS = {"<>", "IS DISTINCT FROM"}


def _lossy_comparisons(site: AttachmentSite, conjuncts: Iterable[ir.ScalarExpr], compared: set[ir.ScalarExpr]) -> list[Hazard]:
    """Each equality in `conjuncts`, at any depth (`x = 1 OR y = 2` is two),
    that compares typed operands lossily (`_lossy_pair`); an IN list compares
    its operand with each value."""
    found = []
    pending = list(conjuncts)
    while pending:
        node = pending.pop(0)
        if node in compared:
            continue
        compared.add(node)
        match node:
            case ir.Equality(left=left, right=right) | ir.NullSafeEquality(left=left, right=right):
                pairs = [(left, right)]
            case ir.Call(function=function, arguments=(left, right)) if function.name in _EQUALITY_CALLS:
                pairs = [(left, right)]
            case ir.InList(operand=operand, values=values):
                pairs = [(operand, value) for value in values]
            case _:
                pending.extend(child for child in ir.children(node) if isinstance(child, ir.ScalarExpr))
                continue
        for left, right in pairs:
            if (reason := _lossy_pair(left, right)) is None:
                continue
            written = node.origin.detail
            for operand in (left, right):
                if isinstance(operand, ir.ColumnRef) and operand.origin.detail.startswith("__having."):
                    written = written.replace(operand.origin.detail, operand.column.name)  # HAVING reads the grouped columns.
            message, why = reason
            found.append(Hazard(site, Concern.LOSSY_COMPARISON, f"{written} is a lossy comparison: {message}", why))
            break  # One Hazard for the comparison.
    return found


def _lossy_pair(left: ir.ScalarExpr, right: ir.ScalarExpr) -> tuple[str, Result] | None:
    """Why `left = right` is lossy, with the failed `exact_comparison`: a
    float on a side, whatever the other; or text against a number, or text
    that is not a string literal against any other known type."""
    first, second = scalar_typing(left).value, scalar_typing(right).value
    exact = exact_comparison(left, right)
    if exact.value:
        return None
    for operand, typing in ((left, first), (right, second)):
        if typing is not None and typing.floating:
            side = _described(operand)
            return (
                f"{side} is {typing.comparison_type}, a floating-point type, so values that differ may compare equal; "
                "compare within a tolerance or use an exact type",
                Result(False, f"{side} is {typing.comparison_type}, a floating-point type, compared for exact equality", (left, right), [exact]),
            )
    if first is None or second is None or first.text == second.text:
        return None
    (text, _), (other, other_typing) = ((left, first), (right, second)) if first.text else ((right, second), (left, first))
    if _string_literal(text) and not other_typing.exact_numeric:
        return None  # A string literal beside a date, a boolean, a UUID: read as that type.
    return (
        f"{_described(text)} is text and {_described(other)} is {other_typing.comparison_type}: the text is cast, so different "
        "strings may match one value ('01' and '1' both equal 1); cast explicitly",
        Result(False, f"{_described(text)} is text compared with {other_typing.comparison_type}, which casts the text", (left, right), [exact]),
    )


def _string_literal(operand: ir.ScalarExpr) -> bool:
    return isinstance(operand, ir.Constant) and operand.value is not None and operand.value.type == "string"


def _described(operand: ir.ScalarExpr) -> str:
    """`operand` for a message: a column by name, else as written."""
    match operand:
        case ir.ColumnRef(column=column):
            return quoted(column.name)
        case _:
            return operand.origin.detail


def _scalar_subquery(site: AttachmentSite, join: ir.Join) -> list[Hazard]:
    """A scalar subquery that may return more than one row.

    Its join is many to one by construction (more rows fail the query), so
    the question is asked of its body: uncorrelated, under the implied LIMIT
    1, whether the body has at most one row (the empty set is a Unique Set);
    correlated, whether the columns ON binds reach the body's Row Identity."""
    match join.right:
        case ir.Limit(input=body) if join.predicate is None:
            proof = _reaches_row_identity(_closure(body, frozenset(), frozenset()))
            reason = "it is not proved to have at most one row"
        case _:
            proof = _at_most_one_match(join, "right")
            reason = "the columns its WHERE binds to the outer row are not proved to be a Unique Set"
    if proof.value:
        return []
    message = f"this scalar subquery may return more than one row, a runtime error: {reason}"
    return [Hazard(site, Concern.SCALAR_SUBQUERY, message, proof)]


# Inflated aggregates ------------------------------------------------------------------


def _inflated_aggregates(site: AttachmentSite, aggregate: ir.Aggregate, join_labels: dict[ir.Join, str]) -> list[Hazard]:
    """Each aggregate call whose input rows a join may repeat."""
    found: list[Hazard] = []
    for call in aggregate.calls:
        inputs = [ir.determinants(argument) for argument in call.arguments]
        if any(columns is None for columns in inputs):
            continue  # An argument whose columns are unknown.
        columns = frozenset(column for columns in inputs if columns is not None for column in columns)
        if not columns:
            # `count(*)`, or a constant: it counts the input's rows.
            for join, path, proof in _many_to_many_joins(aggregate.input, []):
                if _unrepeated(aggregate.input, join.left, path) or _unrepeated(aggregate.input, join.right, path):
                    continue
                message = (
                    f"{call.description} counts the rows of {_label(join, join_labels)}, which is not proved "
                    "to repeat rows of only one input: rows may be counted more than once"
                )
                found.append(Hazard(site, Concern.POSSIBLY_INFLATED_AGGREGATE, message, proof))
            continue
        repeated = _repeating_join(aggregate.input, columns)
        if repeated is None:
            continue
        join, side, path, proof = repeated
        if _unrepeated(aggregate.input, side, path):
            continue  # A filter keeps one row per key after all (`WHERE o.id = 1`).
        if unique_join(join).value:
            concern, why = Concern.INFLATED_AGGREGATE, "is one to many, and the argument is on the side with one row per key"
        else:
            concern, why = Concern.POSSIBLY_INFLATED_AGGREGATE, "is not proved to repeat rows of only one input"
        message = (
            f"{call.description} reads rows that {_label(join, join_labels)} may repeat: the join {why}, "
            "so a value may be counted more than once"
        )
        found.append(Hazard(site, concern, message, proof))
    return found


def _repeating_join(
    relation: ir.RelationExpr, columns: frozenset[ir.OutputColumn]
) -> tuple[ir.Join, ir.RelationExpr, list[ir.RelationExpr], Result] | None:
    """The first join, from `relation` down to the input `columns` come from,
    not proved to keep that input's rows unrepeated: the join, that input,
    the stages from `relation` down to the join, and the failed proof. None
    when every join on the way is proved, or the columns cannot be traced to
    one input of a join."""
    path: list[ir.RelationExpr] = []
    while True:
        path.append(relation)
        upstream = _upstream(relation, columns)
        if upstream is None:
            return None
        match relation:
            case ir.Join(kind="semi" | "anti"):
                side = relation.left  # It never repeats a row.
            case ir.Join():
                if upstream <= set(relation.left.output_columns):
                    side, proof = relation.left, many_to_one_join(relation)
                elif upstream <= set(relation.right.output_columns):
                    side, proof = relation.right, one_to_many_join(relation)
                else:
                    return None  # The argument reads both inputs.
                if not proof.value and _has_unique_set(side):
                    return relation, side, path, proof
            case ir.Filter(input=side) | ir.Alias(source=side) | ir.Project(input=side) | ir.Limit(input=side):
                pass
            case ir.NamedRelation(body=ir.RelationExpr() as side):
                pass
            case _:
                return None  # A base table, or a stage that drops or merges rows.
        if not upstream <= set(side.output_columns):
            return None
        relation, columns = side, upstream


def _many_to_many_joins(relation: ir.RelationExpr, path: list[ir.RelationExpr]):
    """Each join under `relation` not proved to repeat rows of at most one
    input, both of whose inputs have a known Unique Set, with the stages down
    to it and the failed proof."""
    path = [*path, relation]
    match relation:
        case ir.Join(kind="semi" | "anti", left=left):
            yield from _many_to_many_joins(left, path)
        case ir.Join(left=left, right=right):
            proof = unique_join(relation)
            if not proof.value and _has_unique_set(left) and _has_unique_set(right):
                yield relation, path, proof
            yield from _many_to_many_joins(left, path)
            yield from _many_to_many_joins(right, path)
        case ir.Filter(input=source) | ir.Alias(source=source) | ir.Project(input=source) | ir.Limit(input=source):
            yield from _many_to_many_joins(source, path)
        case ir.NamedRelation(body=ir.RelationExpr() as source):
            yield from _many_to_many_joins(source, path)
        case _:
            pass


def _unrepeated(top: ir.RelationExpr, side: ir.RelationExpr, path: list[ir.RelationExpr]) -> bool:
    """Whether a Unique Set of `side`, carried up `path` (the stages from
    `top` down to the join `side` is an input of), is a Unique Set of `top`:
    `side`'s rows are not repeated there after all."""
    for key in minimal_keys(side):
        lifted: list[ir.OutputColumn] = list(key)
        for stage in reversed(path):
            passed = {
                output.scalar_expr.column: output for output in stage.output_columns if isinstance(output.scalar_expr, ir.ColumnRef)
            }
            if not all(column in passed for column in lifted):
                break
            lifted = [passed[column] for column in lifted]
        else:
            members = frozenset(lifted)
            if _reaches_row_identity(_closure(top, members, members)).value:
                return True
    return False


def _upstream(relation: ir.RelationExpr, columns: frozenset[ir.OutputColumn]) -> frozenset[ir.OutputColumn] | None:
    """The input columns `columns` of `relation` are computed from, if known."""
    found: set[ir.OutputColumn] = set()
    for column in columns:
        inputs = ir.determinants(column.scalar_expr)
        if inputs is None:
            return None
        found.update(inputs)
    return frozenset(found)


def _has_unique_set(relation: ir.RelationExpr) -> bool:
    """Some set of `relation`'s columns is a Unique Set: its rows are distinct."""
    columns = frozenset(relation.output_columns)
    return bool(columns) and _reaches_row_identity(_closure(relation, columns, columns)).value


def _label(join: ir.Join, join_labels: dict[ir.Join, str]) -> str:
    return join_labels.get(join, "a join")


# Arbitrary LIMIT -------------------------------------------------------------


def _arbitrary_limit(site: AttachmentSite, limit: ir.Limit, keys: tuple[ir.OutputColumn, ...] | None) -> list[Hazard]:
    """A LIMIT whose sort keys leave two different rows tied.

    Rows that agree on every selected column are interchangeable, so the keys
    need only strictly determine the selected columns (NULL equal to NULL, as
    ORDER BY ties them), not a row of the input. Under a projection the keys
    are input columns it may not select, so the question is asked there. A
    key that does not compare by identity (a collation, a float) ties
    different values, so it determines nothing here.
    """
    if limit.count == 0 or keys is None:
        return []
    relation = limit.input
    if isinstance(relation, ir.Project):
        scope, needed = relation.input, {column: _needed(column) for column in relation.output_columns}
    else:
        scope, needed = relation, {column: frozenset({column}) for column in relation.output_columns}
    exact = tuple(key for key in keys if _ties_identical(key))
    closure = _closure(scope, frozenset(exact), frozenset())
    loose = [column for column, inputs in needed.items() if inputs is None or not inputs <= closure.value.columns]
    if not loose:
        return []
    names = quoted_all(column.name for column in loose)
    reason = f"the ORDER BY does not determine ({names}), so rows tied on it" if keys else "with no ORDER BY, rows"
    message = f"{reason} come in an arbitrary order and LIMIT may keep different rows on each run: order by a key as well"
    return [Hazard(site, Concern.ARBITRARY_LIMIT, message, closure)]


def _ties_identical(column: ir.OutputColumn) -> bool:
    """Whether rows ORDER BY ties on `column` hold identical values of it."""
    return _identity_comparison(column).value


def _needed(column: ir.OutputColumn) -> frozenset[ir.OutputColumn] | None:
    """The input columns a projected column's value is a function of, if known."""
    inputs = ir.determinants(column.scalar_expr)
    return None if inputs is None else frozenset(inputs)
