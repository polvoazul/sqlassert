"""Grouping: GROUP BY and its aggregates, HAVING, and DISTINCT."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.ir.convert.builtins import dialect_builtins
from sqlassert.ir.convert.shared import (
    _Binding, _Lowered, _placed, _pass_output_columns, _source_line, _and, _filter_conjuncts, _unsupported_grouping, _only_star, _matching_output,
    _unaliased, _NOT_A_FUNCTION_OF_ITS_COLUMNS,
)

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Aggregation:
    def _lower_aggregate(self: IrParser, lowered: _Lowered, select: exp.Select, keys: list[Expr]) -> ir.RelationExpr | None:
        """`select` grouped by `keys`; [] is one group, one row however many
        rows its input has. HAVING filters the groups (`_lower_having`). A
        key not selected, or an aggregate only HAVING reads, is a hidden
        output of the Aggregate, which a Project then drops: a key still
        splits the groups, and HAVING may read either.

        An item computed over aggregates (`max(sal) + 1`) is computed by that
        Project from the Aggregate's outputs: each repeatable aggregate call
        it contains is one output, shared with the item or HAVING conjunct
        written the same, and so is each column outside them. HAVING's facts
        about `max(sal)` then hold of the item's operand."""
        if _unsupported_grouping(select) is not None:
            return None
        if select.args.get("where") is not None:
            lowered = self._filter(lowered, select.args["where"])

        items: list[Expr] = list(select.expressions)
        selected_names = {item.alias_or_name.lower() for item in items}
        grouped_items: set[int] = set()
        matched: list[Expr] = []
        for group_expression in keys:
            item = _matching_grouping_output(group_expression, select.expressions) or _same_column_alias(group_expression, select.expressions)
            if item is None:
                if (isinstance(group_expression, exp.Literal) and group_expression.is_int) or (
                    isinstance(group_expression, exp.Column) and not group_expression.table
                    and group_expression.name.lower() in selected_names
                ) or group_expression.find(exp.AggFunc, exp.Window, exp.Subquery) is not None:
                    return None  # A position out of range, a name that may be a select alias, or not a key.
                item = exp.alias_(group_expression.copy(), f"{HIDDEN_GROUPING}{len(items)}")
                items.append(item)
            grouped_items.add(id(item))
            matched.append(item)
        computed = {id(item) for item in select.expressions if self._computed_over_aggregates(_unaliased(item))}
        if any(id(item) in computed for item in matched):
            return None  # A grouping position naming an item that aggregates.
        items = [item for item in items if id(item) not in computed]
        # Each part of a computed item is an output: an item or hidden item
        # written the same, when repeatable, else a hidden item of its own.
        parts: dict[int, Expr] = {}
        for item in select.expressions:
            if id(item) not in computed:
                continue
            for part in _aggregate_parts(_unaliased(item)):
                text = part.sql(dialect=self.dialect)
                same = next((
                    other for other in items if self._repeatable(part) and _unaliased(other).sql(dialect=self.dialect) == text
                ), None)
                if same is None:
                    same = exp.alias_(part.copy(), f"{HIDDEN_AGGREGATE}{len(items)}")
                    items.append(same)
                parts[id(part)] = same
        having = select.args.get("having")
        if having is not None:
            # An aggregate HAVING reads that no item writes: a hidden output,
            # like a grouping key not selected, that `_lower_having` reads.
            written = {_unaliased(item).sql(dialect=self.dialect) for item in items}
            for call in _outermost_aggregate_calls(having.this):
                text = call.sql(dialect=self.dialect)
                if text not in written and self._repeatable(call):
                    written.add(text)
                    items.append(exp.alias_(call.copy(), f"{HIDDEN_AGGREGATE}{len(items)}"))

        output_columns = self._aggregate_output_columns(items, lowered, grouped_items)
        grouping_outputs = [output_columns[next(index for index, item in enumerate(items) if item is match)] for match in matched]
        # Each call of the items, then each call only HAVING writes.
        written_calls = [
            call for item in select.expressions for call in item.find_all(exp.AggFunc)
            if call.find_ancestor(exp.Window, exp.Select) is select
        ]
        if having is not None:
            texts = {call.sql(dialect=self.dialect) for call in written_calls}
            for call in having.find_all(exp.AggFunc):
                text = call.sql(dialect=self.dialect)
                if call.find_ancestor(exp.Window, exp.Select) is select and text not in texts:
                    texts.add(text)
                    written_calls.append(call)
        calls = tuple(
            ir.AggregateCall(
                origin=self._origin(call), description=call.sql(dialect=self.dialect),
                arguments=tuple(
                    self._lower_expression(argument, lowered.bindings, schema_complete=lowered.relation.is_schema_complete)
                    for argument in _aggregate_arguments(call)
                ),
            )
            for call in written_calls
        )
        aggregate = ir.Aggregate(
            origin=_placed(self._origin(select), select.args.get("group")), output_columns=output_columns, is_schema_complete=True, input=lowered.relation,
            grouping_outputs=tuple(grouping_outputs), calls=calls,
        )
        relation: ir.RelationExpr = aggregate if having is None else self._lower_having(aggregate, items, having)
        if len(items) == len(select.expressions) and all(item is written for item, written in zip(items, select.expressions)):
            return relation
        origin = self._origin(select)
        position = {id(item): index for index, item in enumerate(items)}
        selected: list[ir.OutputColumn] = []
        for item in select.expressions:
            if id(item) not in computed:
                selected.extend(_pass_output_columns((relation.output_columns[position[id(item)]],), origin))
                continue
            values = {
                part: ir.ColumnRef(origin=self._origin(other), column=relation.output_columns[position[id(other)]])
                for part, other in parts.items()
            }
            self._grouped_values.update(values)
            try:
                value = self._lower_expression(_unaliased(item), (), schema_complete=True)
            finally:
                for key in values:
                    del self._grouped_values[key]
            selected.append(ir.OutputColumn(origin=self._placed(item), name=item.alias_or_name, scalar_expr=value))
        return ir.Project(origin=origin, output_columns=tuple(selected), is_schema_complete=True, input=relation)

    def _lower_having(self: IrParser, aggregate: ir.Aggregate, items: list[Expr], having: exp.Having) -> ir.Filter:
        """HAVING as a Filter of the grouped rows. A condition reads the
        aggregate's output columns, so each part of it written as a select
        item is that item's column (`count(*) > 1` beside `count(*) AS c` is
        `c > 1`), and so is each aggregate no item writes, a hidden item
        (`_lower_aggregate`). A conjunct still reading anything else (a column
        neither grouped nor aggregated, an aggregate whose repeated text may
        differ, a subquery) is opaque: it removes groups for a reason not
        known, which keeps every fact that holds of the groups, and states
        nothing of its own: no selected column can show it."""
        qualifier = "__having"
        bindings = tuple(_Binding(qualifier, f"c{index}", column) for index, column in enumerate(aggregate.output_columns))
        written: dict[str, int] = {}
        for index, item in enumerate(items):
            expression = _unaliased(item)
            if self._repeatable(expression):
                written.setdefault(expression.sql(dialect=self.dialect), index)

        def selected(node: Expr) -> Expr:
            index = written.get(node.sql(dialect=self.dialect))
            return node if index is None or isinstance(node, exp.Literal) else exp.column(f"c{index}", table=qualifier)

        origin = self._origin(having)
        parts: list[ir.ScalarExpr] = []
        for conjunct in _filter_conjuncts(having.this):
            rewritten = conjunct.copy().transform(selected)
            unknown = any(
                column.table != qualifier for column in rewritten.find_all(exp.Column)
            ) or rewritten.find(exp.AggFunc, exp.Subquery, exp.Window) is not None
            if unknown:
                parts.append(ir.OpaqueExpression(origin=self._origin(conjunct), description=conjunct.sql(dialect=self.dialect)))
            else:
                parts.append(self._lower_expression(rewritten, bindings, schema_complete=True, line=_source_line(conjunct)))
        return ir.Filter(
            origin=origin, output_columns=_pass_output_columns(aggregate.output_columns, origin), is_schema_complete=True,
            input=aggregate, predicate=_and(tuple(parts), origin),
        )

    def _computed_over_aggregates(self: IrParser, expression: Expr) -> bool:
        """Whether a grouped select item computes a value from aggregate
        calls, rather than being one: `max(sal) + 1`, not `max(sal)`. One
        with a window or a subquery stays an Aggregate output."""
        return (
            not _is_aggregate_call(expression) and bool(_outermost_aggregate_calls(expression))
            and expression.find(exp.Window, exp.Query, exp.Subquery) is None
        )

    def _repeatable(self: IrParser, expression: Expr) -> bool:
        """Whether every occurrence of `expression`'s SQL text in one grouped
        select has one value per group. Repeated text need not denote the same
        evaluation: only modelled pure expressions and aggregates over pure
        inputs qualify, not a literal (which a name may shadow)."""
        return not isinstance(expression, exp.Literal) and all(
            not isinstance(node, _NOT_A_FUNCTION_OF_ITS_COLUMNS)
            and (not isinstance(node, exp.Func) or type(node) in dialect_builtins(self.semantics))
            or isinstance(node, exp.Count | exp.Sum | exp.Min | exp.Max | exp.Avg | exp.Star)
            for node in expression.walk()
        )

    def _lower_distinct(self: IrParser, lowered: _Lowered, select: exp.Select, items: list[Expr]) -> ir.Distinct | None:
        distinct = select.args.get("distinct")
        if distinct is None or select.args.get("having") is not None or _only_star(items):
            return None
        if select.args.get("where") is not None:
            lowered = self._filter(lowered, select.args["where"])
        return ir.Distinct(
            origin=self._placed(select), output_columns=self._selected_output_columns(items, lowered),
            is_schema_complete=True, input=lowered.relation,
        )

    def _aggregate_output_columns(self: IrParser, items: list[Expr], source: _Lowered, grouped_items: set[int]) -> tuple[ir.OutputColumn, ...]:
        """Each item of a grouped select. A column outside every aggregate must
        be one the grouping determines (`_grouping_determined`): any other
        (SQLite's bare column) makes its item opaque (ADR 0006)."""
        grouped = {
            id(item): self._lower_expression(
                item.this if isinstance(item, exp.Alias) else item, source.bindings, schema_complete=source.relation.is_schema_complete,
            )
            for item in items if id(item) in grouped_items
        }
        determined = self._grouping_determined({
            lowered.column for lowered in grouped.values() if isinstance(lowered, ir.ColumnRef)
        }, source.relation)
        # Grouped by nothing (no grouped items), the one row exists even
        # over no input rows, where an aggregate of its values is NULL.
        empty = not grouped_items
        output_columns: list[ir.OutputColumn] = []
        for item in items:
            expression = item.this if isinstance(item, exp.Alias) else item
            lowered = grouped[id(item)] if id(item) in grouped else self._lower_grouped(expression, source, determined, empty=empty)
            if id(item) not in grouped_items and _reads_ungrouped_column(lowered, determined):
                lowered = ir.OpaqueExpression(origin=self._origin(expression), description=expression.sql(dialect=self.dialect))
                self._unsupported.append((lowered, "a column neither grouped nor inside an aggregate"))
            if id(item) in grouped_items:
                # A grouping key is typed like a projected item: `_output_column`.
                output_columns.append(self._output_column(item, expression, lowered))
            else:
                output_columns.append(ir.OutputColumn(origin=self._placed(item), name=item.alias_or_name, scalar_expr=lowered))
        return tuple(output_columns)

    def _lower_grouped(
        self: IrParser, expression: Expr, source: _Lowered, determined: Callable[[ir.OutputColumn], bool], *, empty: bool,
    ) -> ir.ScalarExpr:
        """`expression`, computed once per group of `source`'s rows: each
        aggregate call is its value (`_aggregate_value`), and each column
        outside them the grouping determines is one value per group, an
        AnyAggregate. Any other column is left as it is, for the caller to
        reject; windows and subqueries are not entered."""
        values: dict[int, ir.ScalarExpr] = {}
        pending: list[Expr] = [expression]
        while pending:
            node = pending.pop()
            if isinstance(node, exp.Window | exp.Query | exp.Subquery):
                continue
            if _is_aggregate_call(node):
                value = self._aggregate_value(node, source, empty=empty)
                if value is not None:
                    values[id(node)] = value
                continue
            if isinstance(node, exp.Column):
                column = self._lower_expression(node, source.bindings, schema_complete=source.relation.is_schema_complete)
                if isinstance(column, ir.ColumnRef) and determined(column.column):
                    values[id(node)] = ir.AnyAggregate(origin=column.origin, input=column, empty=empty)
                continue
            pending.extend(node.iter_expressions())
        self._grouped_values.update(values)
        try:
            return self._lower_expression(expression, source.bindings, schema_complete=source.relation.is_schema_complete)
        finally:
            for key in values:
                del self._grouped_values[key]

    def _aggregate_value(self: IrParser, call: Expr, source: _Lowered, *, empty: bool) -> ir.ScalarExpr | None:
        """The value of an aggregate `call` over a group of `source`'s rows,
        or None when it is not modelled. `min`, `max` and `any_value` pick a
        value of their argument (AnyAggregate), `sum` and `avg` accumulate
        its non-null values where that is never NULL (Accumulation,
        `checked_sum`), and `count` is never NULL. One with FILTER may
        see none of the group's rows: NULL, but for count."""
        if isinstance(call, exp.Filter):
            call, empty = call.this, True
        origin = self._origin(call)

        def lower(argument: Expr) -> ir.ScalarExpr:
            return self._lower_expression(argument, source.bindings, schema_complete=source.relation.is_schema_complete)

        if isinstance(call, exp.Count):
            return ir.Count(origin=origin, description=call.sql(dialect=self.dialect))
        if (argument := _picked_argument(call)) is not None:
            # One of its argument's values on some row of the group.
            return ir.AnyAggregate(origin=origin, input=lower(argument), empty=empty)
        if (argument := _aggregate_argument(call, (exp.Sum, exp.Avg), distinct=True)) is not None and self.semantics.checked_sum:
            # Elsewhere an overflow or NaN over non-null values may be NULL.
            return ir.Accumulation(origin=origin, input=lower(argument), empty=empty)
        return None

    def _grouping_determined(self: IrParser, grouping: set[ir.OutputColumn], relation: ir.RelationExpr) -> Callable[[ir.OutputColumn], bool]:
        """Whether its `grouping` columns determine a column of `relation`: one of those,
        and every column of a table occurrence whose declared primary key
        they include (SQL's functional dependence on a key, which
        PostgreSQL and MySQL accept)."""
        occurrences: dict[ir.OutputColumn, ir.Alias] = {}
        pending: list[ir.RelationExpr] = [relation]
        while pending:
            node = pending.pop()
            if isinstance(node, ir.Alias):
                occurrences.update((output, node) for output in node.output_columns)
            else:
                pending.extend(child for child in ir.children(node) if isinstance(child, ir.RelationExpr))

        def occurrence(column: ir.OutputColumn) -> tuple[ir.Alias | None, ir.OutputColumn]:
            while column not in occurrences and isinstance(column.scalar_expr, ir.ColumnRef):
                column = column.scalar_expr.column
            return occurrences.get(column), column

        keyed: set[ir.Alias] = set()
        grouped_names: dict[ir.Alias, set[str]] = {}
        for column in grouping:
            alias, output = occurrence(column)
            if alias is not None:
                grouped_names.setdefault(alias, set()).add(output.name.lower())
        for alias, names in grouped_names.items():
            symbol = next((symbol for symbol, named in self._named_relations.items() if named is alias.source), None)
            key = None if symbol is None else self._primary_key(symbol)
            if key and {name.lower() for name in key} <= names:
                keyed.add(alias)
        return lambda column: column in grouping or occurrence(column)[0] in keyed

# A grouping key not selected, kept as a hidden Aggregate output: no SQL name can match it.
HIDDEN_GROUPING = "\0grouping"

# An aggregate HAVING reads that no item writes, a hidden Aggregate output too.
HIDDEN_AGGREGATE = "\0aggregate"


def _same_column_alias(group_expression: Expr, items: list[Expr]) -> Expr | None:
    """The item `GROUP BY x` names when `x` is both the item's alias and the
    column it selects (`t.x AS x`): either reading of the name is that column."""
    if not isinstance(group_expression, exp.Column) or group_expression.table:
        return None
    name = group_expression.name.lower()
    return next((
        item for item in items
        if isinstance(item, exp.Alias) and item.alias.lower() == name and isinstance(item.this, exp.Column) and item.this.name.lower() == name
    ), None)


def _matching_grouping_output(group_expression: Expr, items: list[Expr]) -> Expr | None:
    if isinstance(group_expression, exp.Literal) and group_expression.is_int:
        position = int(group_expression.this)
        return items[position - 1] if 1 <= position <= len(items) else None
    return _matching_output(group_expression, items)


def _aggregate_argument(expression: Expr, kinds: tuple[type[exp.AggFunc], ...], *, distinct: bool = False) -> Expr | None:
    """The one argument of a plain call of one of `kinds`: no FILTER, window,
    or other argument (DuckDB's `max(x, 3)` is a list), and no DISTINCT
    unless `distinct` allows one argument's."""
    if type(expression) not in kinds or isinstance(expression.this, exp.Star) or expression.this is None:
        return None
    if any(value for key, value in expression.args.items() if key != "this"):
        return None
    if isinstance(expression.this, exp.Distinct):
        arguments = expression.this.expressions
        return arguments[0] if distinct and len(arguments) == 1 and not expression.this.args.get("on") else None
    return expression.this


def _picked_argument(expression: Expr) -> Expr | None:
    """The argument of an aggregate whose value is the argument's value on
    some row of the group: `min` and `max` (a non-null one when there is one;
    of distinct values or not, the same) and `any_value`, whatever its NULL
    treatment (DuckDB parses its own as IGNORE NULLS). Not BigQuery's
    `any_value(x HAVING MAX y)`, opaque."""
    if isinstance(expression, (exp.IgnoreNulls, exp.RespectNulls)):
        expression = expression.this
    argument = _aggregate_argument(expression, (exp.Min, exp.Max), distinct=True) or _aggregate_argument(expression, (exp.AnyValue,))
    return None if isinstance(argument, exp.HavingMax) else argument


def _outermost_aggregate_calls(expression: Expr) -> list[Expr]:
    """The aggregate calls of `expression` not inside another, a window or a
    subquery, with the FILTER or NULL treatment written on them."""
    calls: list[Expr] = []
    pending: list[Expr] = [expression]
    while pending:
        node = pending.pop()
        if _is_aggregate_call(node):
            calls.append(node)
        elif not isinstance(node, exp.Window | exp.Query | exp.Subquery):
            pending.extend(node.iter_expressions())
    return calls


def _aggregate_parts(expression: Expr) -> list[Expr]:
    """The aggregate calls of a grouped select item not inside another, and
    its columns outside them: what it is computed from, per group."""
    parts: list[Expr] = []
    pending: list[Expr] = [expression]
    while pending:
        node = pending.pop()
        if _is_aggregate_call(node) or isinstance(node, exp.Column):
            parts.append(node)
        else:
            pending.extend(node.iter_expressions())
    return parts


def _is_aggregate_call(node: Expr) -> bool:
    """An aggregate call, with the FILTER or NULL treatment written on it."""
    while isinstance(node, exp.Filter | exp.IgnoreNulls | exp.RespectNulls | exp.WithinGroup):
        node = node.this
    return isinstance(node, exp.AggFunc)


def _reads_ungrouped_column(lowered: ir.ScalarExpr, determined: Callable[[ir.OutputColumn], bool]) -> bool:
    """Whether `lowered`, an item of a grouped select, reads a column outside
    every aggregate that the grouping columns do not determine (`determined`).
    Windows and subqueries lower opaque, and an aggregate's argument is read
    per row, so every other column `lowered` reads is outside them."""
    pending: list[ir.ScalarExpr] = [lowered]
    while pending:
        node = pending.pop()
        if isinstance(node, ir.ColumnRef):
            if not determined(node.column):
                return True
            continue
        if isinstance(node, ir.AnyAggregate | ir.Accumulation | ir.Count):
            continue
        pending.extend(child for child in ir.children(node) if isinstance(child, ir.ScalarExpr))
    return False


def _aggregate_arguments(call: exp.AggFunc) -> list[Expr]:
    """The value arguments of an aggregate call: none for `count(*)`, the
    listed ones under DISTINCT."""
    this = call.this
    if this is None or isinstance(this, exp.Star):
        return []
    if isinstance(this, exp.Distinct):
        return list(this.expressions)
    if not isinstance(this, Expr):  # An unknown call's name (`main.max(x)` in ClickHouse).
        return list(call.expressions)
    return [this, *call.expressions]
