"""Windows and row subsets: QUALIFY, DISTINCT ON, partitions kept one row each,
and the Knowledge a row number states."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.properties import NonNullColumn, UniqueSet
from sqlassert.ir.convert.shared import (
    _Lowered, _placed, _pass_output_columns, _filter_conjuncts, _set_returning_calls, _schema_path, _only_star, _matching_output, _unaliased,
    _row_number_window,
)

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Windows:
    def _lower_qualify(
        self: IrParser, lowered: _Lowered, select: exp.Select, items: list[Expr], qualify: exp.Qualify,
    ) -> ir.RelationExpr | None:
        """A non-grouped, non-DISTINCT select with a QUALIFY: a conjunct
        `row_number() OVER (PARTITION BY k...) = 1` keeps at most one row per
        partition (`_one_row_per_partition`), any other QUALIFY drops rows for
        a reason not known. None for a select that aggregates without a GROUP
        BY, which no projection stands for."""
        if select.args.get("having") is not None or _only_star(items) or _aggregates(select):
            return None
        found = _row_number_equals_one(qualify.this)
        window, others = found if found is not None else (None, [])
        order = window.args.get("order") if window is not None else None
        relation = self._one_row_per_partition(
            lowered, select, items, None if window is None else window.args.get("partition_by") or (),
            order.expressions if order else (), qualify, qualify.this, rest=exp.and_(*others) if others else None,
        )
        self._note_constant_partition(relation, qualify, select)
        return relation

    def _qualified(
        self: IrParser, relation: ir.RelationExpr | None, select: exp.Select, items: list[Expr], *, grouped: bool,
    ) -> ir.RelationExpr | None:
        """`relation`, the groups (`grouped`) or distinct rows of `select`, after its
        QUALIFY. Over groups, `row_number() OVER (PARTITION BY k...) = 1` with
        every key a selected item keeps one row per partition. Any other
        QUALIFY drops rows for a reason not known: an opaque Filter, which
        keeps every fact of the rows and none that needs them all."""
        qualify = select.args.get("qualify")
        if relation is None or not isinstance(qualify, exp.Qualify):
            return relation
        found = _row_number_equals_one(qualify.this)
        if found is not None and grouped:  # Not over DISTINCT: its window sees the rows before it.
            window, others = found
            plan = self._partition_plan(window.args.get("partition_by") or (), items, grouped=True)
            if plan is not None and all(isinstance(key, int) for key in plan) and len(relation.output_columns) == len(items):
                origin = self._placed(qualify)
                output_columns = _pass_output_columns(relation.output_columns, origin)
                kept = ir.QualifyByPartition(
                    origin=origin, output_columns=output_columns, is_schema_complete=True, input=relation,
                    partition_outputs=tuple(output_columns[key] for key in plan if isinstance(key, int)),
                )
                return kept if not others else self._row_subset(kept, qualify, exp.and_(*others))
        subset = self._row_subset(relation, qualify, qualify.this)
        self._note_constant_partition(subset, qualify, select)
        return subset

    def _note_constant_partition(self: IrParser, relation: ir.RelationExpr, qualify: exp.Qualify, select: exp.Select) -> None:
        """Records `relation`, the select after its QUALIFY, as not modelled
        when a window of the QUALIFY partitions by a constant: its one
        partition is read as an unknown row subset (`_partition_plan`)."""
        if _constant_partition_keys(qualify, select):
            self._unsupported.append((relation, _CONSTANT_PARTITION))

    def _row_subset(self: IrParser, relation: ir.RelationExpr, clause: Expr, dropping: Expr) -> ir.Filter:
        """`relation` after `clause` dropped rows of it for a reason not
        known (`dropping`, as written): an opaque Filter, which keeps every
        fact of each row or of any subset of them, and none that needs them all."""
        origin = self._origin(clause)
        return ir.Filter(
            origin=origin, output_columns=_pass_output_columns(relation.output_columns, origin),
            is_schema_complete=relation.is_schema_complete, input=relation,
            predicate=ir.OpaqueExpression(origin=origin, description=dropping.sql(dialect=self.dialect)),
        )

    def _lower_distinct_on(
        self: IrParser, lowered: _Lowered, select: exp.Select, items: list[Expr], on: Expr,
    ) -> ir.RelationExpr | None:
        """`DISTINCT ON (k...)` keeps one row per distinct `k...`, like
        `QUALIFY ROW_NUMBER() OVER (PARTITION BY k...) = 1`. Its ORDER BY only
        picks which row survives, and may name outputs, so it is not lowered.
        A QUALIFY beside it drops rows first, and the one row per key is still
        one: its Filter follows."""
        if select.args.get("having") is not None or _only_star(items):
            return None
        keys = on.expressions if isinstance(on, exp.Tuple) else [on]
        distinct = select.args["distinct"]
        relation = self._one_row_per_partition(lowered, select, items, keys, (), distinct, distinct)
        qualify = select.args.get("qualify")
        return relation if qualify is None else self._row_subset(relation, qualify, qualify.this)

    def _one_row_per_partition(
        self: IrParser, lowered: _Lowered, select: exp.Select, items: list[Expr], partitions: Sequence[Expr] | None,
        order: Sequence[exp.Ordered], clause: Expr, dropping: Expr, rest: Expr | None = None,
    ) -> ir.RelationExpr:
        """The projection of `items` over `lowered`, keeping one row per
        distinct value of the key expressions `partitions` (none: one row in
        all), as `clause` does. A key that is not an item is a hidden output
        of the operation, which a Project then drops, as for a grouping key
        (`_lower_aggregate`): a selected set of columns that determines every
        key still has one row per value. `partitions` None, or a key that
        cannot be read as one input expression (`_partition_plan`), is any
        other clause: a row subset, `dropping` as written. `rest`, the other
        conjuncts of a QUALIFY beside the one that keeps one row per
        partition, drop rows after it (a QUALIFY evaluates its whole
        predicate on the windowed rows): an opaque Filter follows."""
        if select.args.get("where") is not None:
            lowered = self._filter(lowered, select.args["where"])
        origin = _placed(self._origin(select), clause)
        plan = None if partitions is None else self._partition_plan(partitions, items)
        if plan is None:
            lowered, _ = self._join_scalar_subqueries(lowered, items)
            return self._row_subset(self._project(lowered, items, origin), clause, dropping)

        hidden = [
            exp.alias_(key.copy(), f"{HIDDEN_PARTITION}{len(items) + index}")
            for index, key in enumerate(key for key in plan if not isinstance(key, int))
        ]
        output_columns = self._selected_output_columns([*items, *hidden], lowered)
        hidden_outputs = iter(output_columns[len(items):])
        partition_outputs = tuple(output_columns[key] if isinstance(key, int) else next(hidden_outputs) for key in plan)
        ordering = tuple(
            self._lower_expression(ordered.this, lowered.bindings, schema_complete=lowered.relation.is_schema_complete)
            for ordered in order
        )
        qualified = ir.QualifyByPartition(
            origin=origin, output_columns=output_columns, is_schema_complete=True, input=lowered.relation,
            partition_outputs=partition_outputs, ordering=ordering,
        )
        kept: ir.RelationExpr = qualified if not hidden else ir.Project(
            origin=origin, output_columns=_pass_output_columns(output_columns[:len(items)], origin),
            is_schema_complete=True, input=qualified,
        )
        return kept if rest is None else self._row_subset(kept, clause, rest)

    def _partition_plan(self: IrParser, partitions: Sequence[Expr], items: list[Expr], *, grouped: bool = False) -> list[int | Expr] | None:
        """Each partition key as the position of the select item it is written
        as, or else the key itself; None when one cannot be read as one
        expression of the input, so the partition it makes is not known. A key
        is read as written over the input's columns, so it must be the same
        value wherever it is evaluated (not a window, subquery, aggregate
        over rows, literal or a call whose value varies) and no bare name in it may be a select
        alias that is not that column (`_reads_alias`). A star's column
        (`meta["star"]`) is written as its bare or qualified name."""
        plan: list[int | Expr] = []
        for key in partitions:
            if (
                key.find(exp.Window, exp.Query, exp.Subquery) is not None
                or (not grouped and key.find(exp.AggFunc) is not None)
                or not self._repeatable(key) or _reads_alias(key, items)
            ):
                return None
            item = _matching_output(key, items) or _star_output(key, items)
            plan.append(key if item is None else next(index for index, other in enumerate(items) if other is item))
        return plan

    def _state_row_numbers(self: IrParser, items: list[Expr], columns: list[ir.OutputColumn]) -> None:
        """Knowledge of each select item that is exactly `row_number() OVER
        (PARTITION BY k...)`: it is never NULL, and among the rows of the
        select's input sharing `k...` (NULLs share one partition) its values
        are distinct, so `(k..., rn)` is a Unique Set of the relation that
        computes it, whatever filter or LIMIT follows. A filter that pins `rn`
        (`rn = 1`) then leaves `k...` unique, by the same closure as any
        constant.

        Each key must be a selected item (`_partition_plan`: also refusing a
        key that is not one value per row, or that may read an alias), so the
        Unique Set is stated over output columns; any other is not stated, and
        so is none beside a set-returning call, which some engines evaluate
        after the window. RANK and DENSE_RANK repeat on ties, and a named
        window may add keys the item does not write: neither is a row number
        here. A row number inside an expression is no item of its own."""
        if not any(_row_number_window(_unaliased(item)) for item in items) or any(_set_returning_calls(item, self.dialect) for item in items):
            return
        for item, column in zip(items, columns):
            window = _row_number_window(_unaliased(item))
            if window is None or window.args.get("alias") is not None:
                continue
            plan = self._partition_plan(window.args.get("partition_by") or (), items)
            if plan is None or not all(isinstance(key, int) for key in plan):
                continue
            keys = {columns[key] for key in plan if isinstance(key, int)}
            self._knowledge.append(NonNullColumn(column=column))
            self._knowledge.append(UniqueSet(columns=frozenset({*keys, column})))
            # What it is is modelled: an UNKNOWN proof is not for lack of window support.
            self._unsupported = [(node, construct) for node, construct in self._unsupported if node is not column.scalar_expr]

# A partition key not selected, kept as a hidden output of its QualifyByPartition: no SQL name can match it.
HIDDEN_PARTITION = "\0partition"
_CONSTANT_PARTITION = "a constant PARTITION BY key"


def _reads_alias(key: Expr, items: list[Expr]) -> bool:
    """Whether a bare name in `key` may read a select alias rather than the
    input's column: some item is aliased that name and is not that column."""
    for column in key.find_all(exp.Column):
        if column.table:
            continue
        for item in items:
            expression = _unaliased(item)
            if item.alias_or_name.lower() == column.name.lower() and not (
                isinstance(expression, exp.Column) and expression.name.lower() == column.name.lower()
            ):
                return True
    return False


def _aggregates(select: exp.Select) -> bool:
    """Whether `select` computes an aggregate outside any window of its own."""
    return any(
        node.find_ancestor(exp.Window, exp.Select) is select
        for item in select.expressions for node in item.find_all(exp.AggFunc)
    )


def _star_output(partition: Expr, items: list[Expr]) -> Expr | None:
    """The item a star expanded to that the column `partition` reads, if one."""
    if not isinstance(partition, exp.Column) or isinstance(partition.this, exp.Star):
        return None
    matches = [
        item for item in items
        if isinstance(column := item.this if isinstance(item, exp.Alias) else item, exp.Column) and column.meta.get("star")
        and column.name.lower() == partition.name.lower() and (not partition.table or column.table.lower() == partition.table.lower())
        and (not _schema_path(partition) or _schema_path(column) == _schema_path(partition))
    ]
    return matches[0] if len(matches) == 1 else None


def _row_number_equals_one(predicate: Expr) -> tuple[exp.Window, list[Expr]] | None:
    """The first conjunct of a QUALIFY's `predicate` that is `row_number() OVER
    (...) = 1`, with the other conjuncts. Every conjunct is evaluated on the
    windowed rows and the other conjuncts only drop rows, so the rows kept are
    at most the one per partition that conjunct leaves. A second such conjunct
    over another partition is one of the others: it too bounds the rows, but
    only the first is read as a Unique Set."""
    conjuncts = _filter_conjuncts(predicate)
    for index, conjunct in enumerate(conjuncts):
        if (window := _row_number_is_one(conjunct)) is not None:
            return window, conjuncts[:index] + conjuncts[index + 1:]
    return None


def _row_number_is_one(predicate: Expr) -> exp.Window | None:
    if not isinstance(predicate, exp.EQ):
        return None
    left, right = predicate.this, predicate.expression
    window = left if isinstance(left, exp.Window) else right if isinstance(right, exp.Window) else None
    literal = right if window is left else left
    if window is None or not isinstance(window.this, exp.RowNumber) or window.args.get("alias") is not None:
        return None  # A named window (`OVER w`, `OVER (w ...)`) may partition.
    if not isinstance(literal, exp.Literal) or literal.is_string or literal.this != "1":
        return None
    return window


def _constant_partition_keys(clause: Expr, select: exp.Select) -> list[Expr]:
    """The literals among the PARTITION BY keys of the windows in `clause`
    that belong to `select` (not those of a subquery in it): a constant is
    one partition."""
    return [
        key for window in clause.find_all(exp.Window) if window.find_ancestor(exp.Select) is select
        for key in window.args.get("partition_by") or () if isinstance(key.unnest(), exp.Literal | exp.Boolean | exp.Null)
    ]
