"""WHERE and subqueries: EXISTS, IN, ANY and ALL conjuncts as semi and anti joins, and
scalar subqueries as left joins (decorrelated where they can be)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from sqlglot import Expr, exp

from sqlassert import diagnostics as diag
from sqlassert import ir
from sqlassert.diagnostics import Diagnostic, quoted
from sqlassert.provenance import AttachmentSite
from sqlassert.sql_parse import grouping, marker_position
from sqlassert.ir.convert.shared import (
    _Binding, _Lowered, _pass_output_columns, _source_line, _subquery_conjunct, _Quantified, _and, _unsupported_grouping, _filter_conjuncts, _all_joins, _from_source, _SCALAR_QUALIFIER,
    _scalar_subqueries, _schema_path, _star_only,
)

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Subqueries:
    def _filter(self: IrParser, lowered: _Lowered, where: exp.Where) -> _Lowered:
        """WHERE: each `EXISTS` or quantified comparison with a subquery (`IN`,
        `ANY`, `ALL`), negated or not, as a semi or anti join (Paulley §4.4.2),
        the other conjuncts as one Filter."""
        remaining = []
        for conjunct in _filter_conjuncts(where.this):
            joined = self._subquery_join(lowered, conjunct)
            if joined is None:
                remaining.append(conjunct)
            else:
                lowered = joined
        if not remaining:
            return lowered
        before = lowered.relation.output_columns
        lowered, carried = self._join_scalar_subqueries(lowered, remaining)
        origin = self._placed(where)
        output_columns = _pass_output_columns(lowered.relation.output_columns, origin)
        remapped = {source: output for source, output in zip(lowered.relation.output_columns, output_columns)}
        complete = lowered.relation.is_schema_complete
        relation = ir.Filter(
            origin=origin, output_columns=output_columns, is_schema_complete=complete, input=lowered.relation,
            predicate=self._lower_condition(where.this, remaining, lowered.bindings, schema_complete=complete),
        )
        bindings = tuple(
            replace(binding, column=remapped[binding.column]) for binding in lowered.bindings
        )
        if all(carried[column] is column for column in before):
            return _Lowered(relation, bindings)
        # Scalar subqueries were joined in: keep only the columns from before,
        # so their values stay inside this WHERE.
        kept = tuple(remapped[carried[column]] for column in before)
        project = ir.Project(
            origin=origin, output_columns=_pass_output_columns(kept, origin), is_schema_complete=complete, input=relation,
        )
        projected = dict(zip(kept, project.output_columns))
        return _Lowered(project, tuple(
            replace(binding, column=projected[binding.column])
            for binding in bindings if binding.column in projected
        ))

    def _correlated(self: IrParser, select: exp.Select, inner: _Lowered, outer: _Lowered) -> bool | None:
        """Whether `select` reads the outer scope, only in its WHERE; None when
        it reads it anywhere else, or when a column may belong to either scope."""
        where = select.args.get("where")
        correlated = False
        for column in select.find_all(exp.Column):
            found = self._scope_of(column, inner, outer)
            if found is None:
                return None
            scope, binding = found
            self._scoped_columns[id(column)] = binding.column
            if scope == "outer":
                if where is None or column.find_ancestor(exp.Where) is not where:
                    return None  # Only a WHERE becomes the dependent join's ON.
                correlated = True
        return correlated

    def _scope_of(
        self: IrParser, column: exp.Column, inner: _Lowered, outer: _Lowered
    ) -> tuple[Literal["inner", "outer"], _Binding] | None:
        """The scope a subquery's column belongs to, the innermost that has it,
        and its binding there. None when that is unknown (a table with no
        CREATE may have the column) or the name binds more than one column."""
        name = column.name.lower()

        def one(scope: Literal["inner", "outer"], bindings: list[_Binding]) -> tuple[Literal["inner", "outer"], _Binding] | None:
            return (scope, bindings[0]) if len(bindings) == 1 else None

        if column.table:
            qualifier, schema = column.table.lower(), _schema_path(column)
            for scope, bindings in (("inner", inner.bindings), ("outer", outer.bindings)):
                if any(binding.qualifier == qualifier and (not schema or binding.schema == schema) for binding in bindings):
                    if self._reads_renamed(column, bindings, qualifier, schema, self._origin(column, _source_line(column))):
                        return None
                    return one(scope, [
                        binding for binding in bindings
                        if binding.qualifier == qualifier and (not schema or binding.schema == schema) and binding.name == name
                    ])
            return None
        if self._reads_renamed(column, (*inner.bindings, *outer.bindings), "", "", self._origin(column, _source_line(column))):
            return None
        inner_named = [binding for binding in inner.bindings if binding.name == name and not binding.shadowed and self._owns(binding) != "no"]
        outer_named = [binding for binding in outer.bindings if binding.name == name and not binding.shadowed and self._owns(binding) != "no"]
        owners = {self._owns(binding) for binding in inner_named}
        if "yes" in owners:
            return one("inner", inner_named)
        outer_has = bool(outer_named)
        if "unknown" in owners or (not inner_named and not inner.relation.is_schema_complete and not any(binding.name == name for binding in inner.bindings)):
            if not outer_has:
                return one("inner", inner_named)
            self._warnings.append(Diagnostic(
                diag.AMBIGUOUS_COLUMN,
                f"column {quoted(column.name)} in a subquery may belong to its own FROM or to the outer query, "
                "since some of its tables have no declared columns: qualify it, declare those tables with CREATE TABLE, "
                "or analyze with a database connection (analyze_database)",
                self._origin(column, _source_line(column)),
            ))
            return None
        return one("outer", outer_named) if outer_has else None

    def _owns(self: IrParser, binding: _Binding) -> Literal["yes", "no", "unknown"]:
        """Whether the relation behind `binding` has its column: a declared or
        computed column it has, one its declared table lacks it does not, and
        one made up for a table with no CREATE it may have."""
        base = binding.column
        while isinstance(base.scalar_expr, ir.ColumnRef):
            base = base.scalar_expr.column
        if base in self._absent:
            return "no"
        return "unknown" if base in self._guessed else "yes"

    def _join_scalar_subqueries(
        self: IrParser, lowered: _Lowered, expressions: Sequence[Expr]
    ) -> tuple[_Lowered, dict[ir.OutputColumn, ir.OutputColumn]]:
        """Each scalar subquery in `expressions` joined onto `lowered`, and
        where each of `lowered`'s columns went."""
        carried = {column: column for column in lowered.relation.output_columns}
        for expression in expressions:
            for subquery in _scalar_subqueries(expression):
                joined = self._scalar_subquery_join(lowered, subquery)
                if joined is None:
                    continue
                lowered, remapped = joined
                carried = {column: remapped[current] for column, current in carried.items()}
        return lowered, carried

    def _scalar_subquery_join(
        self: IrParser, lowered: _Lowered, subquery: exp.Subquery
    ) -> tuple[_Lowered, dict[ir.OutputColumn, ir.OutputColumn]] | None:
        """A scalar subquery with body B as a left join of `lowered` with B: no
        row makes it NULL, which is a left join's padding. More than one row
        is a runtime error, so the join is many to one, or the query fails.

        Uncorrelated, B is lowered whole under an implied LIMIT 1, sound since
        it changes the result only when the query would fail: its value is
        the same on every row. Correlated, B's WHERE becomes the ON of a
        dependent join (as for EXISTS), so only a plain select-from-where
        whose value is one of its columns is lowered. Anything else, or a
        column that may belong to either scope, stays opaque."""
        select = subquery.this
        if not isinstance(select, exp.Select) or len(select.expressions) != 1 or _star_only(select):
            return None
        source = _from_source(select)
        if source is None or select.args.get("with") or any(
            join.args.get("method") == "NATURAL" for join in _all_joins(select)
        ) or any(isinstance(node, (exp.Subquery, exp.Exists, exp.Query)) and node is not select for node in select.walk()):
            return None
        right = self._lower_source(source)
        for join in select.args.get("joins") or ():
            right = self._lower_join(right, join)
        correlated = self._correlated(select, right, lowered)
        origin = self._origin(subquery)
        if correlated is None:
            return None
        if not correlated:
            body = self._finish_select(self._lower_select_tail(right, select), select)
            right_relation: ir.RelationExpr = ir.Limit(
                origin=origin, output_columns=_pass_output_columns(body.output_columns, origin),
                is_schema_complete=body.is_schema_complete, input=body, count=1,
            )
            value = right_relation.output_columns[0]
            predicate = None
        else:
            if grouping(select) == [] and not any(select.args.get(key) for key in ("having", "qualify", "distinct", "limit", "offset", "windows")):
                return self._aggregate_subquery_join(lowered, subquery, select, right)
            if grouping(select) is not None or any(select.args.get(key) for key in ("having", "qualify", "distinct", "limit", "offset", "windows")):
                return None
            item = select.expressions[0]
            lowered_value = self._lower_expression(
                item.this if isinstance(item, exp.Alias) else item, right.bindings, schema_complete=right.relation.is_schema_complete,
            )
            if not (isinstance(lowered_value, ir.ColumnRef) and lowered_value.column in right.relation.output_columns):
                return None
            inner = select.args.get("where")
            predicate = None if inner is None else self._lower_condition(
                inner.this, _filter_conjuncts(inner.this), lowered.bindings + right.bindings,
                schema_complete=lowered.relation.is_schema_complete and right.relation.is_schema_complete,
            )
            right_relation, value = right.relation, lowered_value.column
        input_columns = lowered.relation.output_columns + right_relation.output_columns
        output_columns = _pass_output_columns(input_columns, origin)
        remapped = dict(zip(input_columns, output_columns))
        join = ir.Join(
            origin=origin, output_columns=output_columns,
            is_schema_complete=lowered.relation.is_schema_complete and right_relation.is_schema_complete,
            kind="left", left=lowered.relation, right=right_relation, predicate=predicate, scalar_subquery=True,
        )
        position = marker_position(select)
        if position is not None:
            self._scalar_subqueries.append((AttachmentSite("scalar subquery", position[1], position[0], True), join))
        qualifier = f"{_SCALAR_QUALIFIER}{len(self._scalar_values)}"
        self._scalar_values[id(subquery)] = qualifier
        bindings = (
            *(replace(binding, column=remapped[binding.column]) for binding in lowered.bindings),
            _Binding(qualifier, _SCALAR_QUALIFIER, remapped[value]),
        )
        return _Lowered(join, bindings), remapped

    def _aggregate_subquery_join(
        self: IrParser, lowered: _Lowered, subquery: exp.Subquery, select: exp.Select, right: _Lowered,
    ) -> tuple[_Lowered, dict[ir.OutputColumn, ir.OutputColumn]] | None:
        """A correlated scalar subquery whose value is one aggregate call,
        `(SELECT agg(...) FROM r WHERE r.k = outer.k AND p)`, decorrelated:
        r filtered by p, grouped by k, left joined on `k = outer.k`. Each
        outer row meets at most its one group, and its value is a function of
        the key. A row with no group gets the aggregate over no rows: NULL,
        the join's padding, for the aggregates whose value over no rows is
        NULL (`_EMPTY_NULL_AGGREGATES`); a count's is 0 (the count bug), so its
        value is `coalesce(count, 0)`; any other aggregate is not
        decorrelated. Nor is one whose arguments read the outer row: SQL
        then makes it an aggregate of the outer query. Only equalities to outer
        columns of the same declared type correlate it: grouping by `k`
        then merges exactly the rows one outer value matches."""
        where = select.args.get("where")
        item = select.expressions[0]
        value_expression = item.this if isinstance(item, exp.Alias) else item
        if where is None or not isinstance(value_expression, _EMPTY_NULL_AGGREGATES | exp.Count):
            return None
        if any(
            found is None or found[0] != "inner"
            for found in (self._scope_of(column, right, lowered) for column in value_expression.find_all(exp.Column))
        ):
            return None
        keys: list[tuple[Expr, ir.OutputColumn, ir.OutputColumn]] = []  # (inner column, inner, outer)
        inner_only: list[Expr] = []
        for conjunct in _filter_conjuncts(where.this):
            scoped = [self._scope_of(column, right, lowered) for column in conjunct.find_all(exp.Column)]
            if any(found is None for found in scoped):
                return None
            scopes = {found[0] for found in scoped if found is not None}
            if scopes <= {"inner"}:
                inner_only.append(conjunct)
                continue
            if not isinstance(conjunct, exp.EQ) or not isinstance(conjunct.this, exp.Column) or not isinstance(conjunct.expression, exp.Column):
                return None
            sides = [(node, self._scope_of(node, right, lowered)) for node in (conjunct.this, conjunct.expression)]
            inner = [(node, found[1].column) for node, found in sides if found is not None and found[0] == "inner"]
            outer = [found[1].column for _, found in sides if found is not None and found[0] == "outer"]
            if len(inner) != 1 or len(outer) != 1:
                return None
            if _traced_comparison_type(inner[0][1]) is None or _traced_comparison_type(inner[0][1]) != _traced_comparison_type(outer[0]):
                return None
            keys.append((inner[0][0], inner[0][1], outer[0]))
        if not keys:
            return None
        grouped = select.copy()
        grouped.set("expressions", [
            *(exp.alias_(node.copy(), f"k{index}") for index, (node, _, _) in enumerate(keys)), exp.alias_(value_expression.copy(), "value"),
        ])
        grouped.set("where", exp.Where(this=exp.and_(*(conjunct.copy() for conjunct in inner_only))) if inner_only else None)
        grouped.set("group", exp.Group(expressions=[node.copy() for node, _, _ in keys]))
        body = self._lower_select_tail(right, grouped)
        if not isinstance(body, ir.Aggregate):
            return None
        origin = self._origin(subquery)
        predicate = _and(tuple(
            ir.Equality(origin=origin, left=ir.ColumnRef(origin=origin, column=outer), right=ir.ColumnRef(origin=origin, column=body.output_columns[index]))
            for index, (_, _, outer) in enumerate(keys)
        ), origin)
        input_columns = lowered.relation.output_columns + body.output_columns
        output_columns = _pass_output_columns(input_columns, origin)
        remapped = dict(zip(input_columns, output_columns))
        join = ir.Join(
            origin=origin, output_columns=output_columns, is_schema_complete=lowered.relation.is_schema_complete,
            kind="left", left=lowered.relation, right=body, predicate=predicate, scalar_subquery=True,
        )
        position = marker_position(select)
        if position is not None:
            self._scalar_subqueries.append((AttachmentSite("scalar subquery", position[1], position[0], True), join))
        relation: ir.RelationExpr = join
        value = remapped[body.output_columns[-1]]
        if isinstance(value_expression, exp.Count):
            passed = _pass_output_columns(output_columns, origin)
            zero = self._constant(origin, ir.LiteralValue(type="numeric", text="0"))
            counted = ir.OutputColumn(origin=origin, name="value", scalar_expr=ir.Coalesce(
                origin=origin, arguments=(ir.ColumnRef(origin=origin, column=value), zero),
            ))
            relation = ir.Project(origin=origin, output_columns=(*passed, counted), is_schema_complete=join.is_schema_complete, input=join)
            remapped = {source: passed[output_columns.index(output)] for source, output in remapped.items()}
            value = counted
        qualifier = f"{_SCALAR_QUALIFIER}{len(self._scalar_values)}"
        self._scalar_values[id(subquery)] = qualifier
        bindings = (
            *(replace(binding, column=remapped[binding.column]) for binding in lowered.bindings),
            _Binding(qualifier, _SCALAR_QUALIFIER, value),
        )
        return _Lowered(relation, bindings), remapped

    def _subquery_join(self: IrParser, lowered: _Lowered, conjunct: Expr) -> _Lowered | None:
        """`EXISTS (SELECT ... FROM r WHERE p)` as a semi join of r on p, and
        `NOT EXISTS` as an anti join; `p` may read the outer row (a dependent
        join, so the IR stays a DAG). A quantified comparison with a subquery
        (`IN`, `ANY`, `ALL`) as a semi or anti join on the comparison
        (`_quantified_predicate`)."""
        matched = _subquery_conjunct(conjunct, self.dialect)
        if matched is None:
            return None
        kind, select, quantified = matched
        if quantified is None:
            source = _from_source(select)
            if source is None or not _exists_as_its_rows(select) or any(join.args.get("method") == "NATURAL" for join in _all_joins(select)):
                return None
            right = self._lower_source(source)
            for join in select.args.get("joins") or ():
                right = self._lower_join(right, join)
            inner = select.args.get("where")
            predicate = None if inner is None else self._lower_condition(
                inner.this, _filter_conjuncts(inner.this), lowered.bindings + right.bindings,
                schema_complete=lowered.relation.is_schema_complete and right.relation.is_schema_complete,
            )
            relation = right.relation
        else:
            subquery = self._lower_query(select)
            if subquery is None or len(subquery.output_columns) != len(quantified.operands):
                return None
            relation = subquery
            predicate = self._quantified_predicate(lowered, subquery, quantified, conjunct)
        return self._filtering_join(lowered, relation, kind, predicate, self._origin(conjunct))

    def _quantified_predicate(
        self: IrParser, lowered: _Lowered, subquery: ir.RelationExpr, quantified: _Quantified, conjunct: Expr,
    ) -> ir.ScalarExpr | None:
        """The ON of the join a quantified comparison lowers to, where `P` is
        the comparison of the operand `x` with a subquery value `a`:

        - `x op ANY` keeps a row when some `P` is TRUE: a semi join on `P`.
        - `NOT x op ANY` (`NOT IN`), when every `P` is FALSE: an anti join on
          `P OR P IS NULL`. A NULL `x` or `a` makes it reject the row, unless
          there are no values.
        - `x op ALL`, when every `P` is TRUE: an anti join on `NOT P OR P IS NULL`.
        - `NOT x op ALL`, when some `P` is FALSE: a semi join on `NOT P`.

        A row `(x, y) IN` compares field by field: `P` is the AND of the
        fields' comparisons, and `P OR P IS NULL` the AND of each field's."""
        origin = self._origin(conjunct, _source_line(conjunct))
        complete = lowered.relation.is_schema_complete
        # `NOT x = a` is `x <> a`, and the other way round. Not `NOT x < a` and
        # `x >= a`: in Trino both are FALSE where x is NaN.
        inverse = {exp.EQ: exp.NEQ, exp.NEQ: exp.EQ}.get(quantified.comparison)
        fields: list[tuple[ir.ScalarExpr, ir.ScalarExpr]] = []  # (P, NOT P) of each field
        for operand, column in zip(quantified.operands, subquery.output_columns):
            value = self._lower_expression(operand, lowered.bindings, schema_complete=complete)

            def compare(comparison: type[exp.Binary], negated: bool = False) -> ir.ScalarExpr:
                """`x op a`, each side's value lowered once, written as the conjunct it stands for."""
                left, right = operand.copy(), exp.column(column.name)
                node = comparison(this=left, expression=right)
                values = {id(left): value, id(right): ir.ColumnRef(origin=subquery.origin, column=column)}
                self._grouped_values.update(values)
                try:
                    return replace(self._lower_expression(exp.Not(this=node) if negated else node, lowered.bindings, schema_complete=complete), origin=origin)
                finally:
                    for key in values:
                        del self._grouped_values[key]

            fields.append((compare(quantified.comparison), compare(inverse) if inverse else compare(quantified.comparison, negated=True)))
        if quantified.kind == "semi":
            return _and(tuple(negation if quantified.negated else compared for compared, negation in fields), origin)
        return _and(tuple(
            ir.Or(origin=origin, parts=(negation if quantified.universal else compared, ir.IsNull(origin=origin, operand=compared)))
            for compared, negation in fields
        ), origin)


def _exists_as_its_rows(select: exp.Select) -> bool:
    """Whether `select` returns a row exactly when its FROM and WHERE have one:
    DISTINCT, a positive LIMIT and grouping by something keep at least one of
    them. Not grouped by nothing (one row whatever its WHERE), nor HAVING,
    QUALIFY, OFFSET or a WITH, which this lowering does not read."""
    if grouping(select) == [] or _unsupported_grouping(select) is not None:
        return False
    limit = select.args.get("limit")
    if limit is not None and not (
        isinstance(limit, exp.Limit) and set(key for key, value in limit.args.items() if value) == {"expression"}
        and _positive_integer(limit.expression)
        or isinstance(limit, exp.Fetch) and _positive_integer(limit.args.get("count"))
        and not (isinstance(options := limit.args.get("limit_options"), exp.LimitOptions) and options.args.get("percent"))
    ):
        return False
    return not any(select.args.get(key) for key in ("having", "qualify", "offset", "with", "windows"))


def _positive_integer(expression: Expr | None) -> bool:
    return isinstance(expression, exp.Literal) and expression.is_int and int(expression.this) > 0


def _traced_comparison_type(column: ir.OutputColumn) -> str | None:
    """The declared comparison type of the column `column` passes on; None for
    text not compared by identity."""
    while column.typing is None and isinstance(column.scalar_expr, ir.ColumnRef):
        column = column.scalar_expr.column
    typing = column.typing
    return None if typing is None or typing.text and not typing.binary_text else typing.comparison_type
# Aggregates whose value over no rows is NULL, so a decorrelated subquery's
# padding is that value. Not count_if, approx_count_distinct and the like: 0.
_EMPTY_NULL_AGGREGATES = (
    exp.Sum | exp.Avg | exp.Min | exp.Max | exp.AnyValue | exp.LogicalAnd | exp.LogicalOr
    | exp.ArgMax | exp.ArgMin | exp.First | exp.Last | exp.Stddev | exp.Variance
)
