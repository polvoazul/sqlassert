"""Queries: a Root Select, view, CTE or subquery body, its set operations
(UNION, INTERSECT, EXCEPT, BY NAME), a SELECT's FROM-to-select-list pipeline,
and LIMIT."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.provenance import AttachmentSite
from sqlassert.sql_parse import marker_position
from sqlassert.ir.convert.shared import (
    _Lowered, _pass_output_columns, _all_joins, _unwrap_query, _from_source, _unlowered_query, _selected_output_names, _ended_set_operation,
    _select_label,
)

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Queries:
    def _lower_query(self: IrParser, query: exp.Query) -> ir.RelationExpr | None:
        """A Root Select, view, CTE, and FROM-subquery body all lower the same way."""
        if isinstance(query, exp.Subquery):
            # Parentheses add no rows, but a LIMIT or OFFSET written after them
            # (`(SELECT ...) LIMIT 2`) keeps a subset of the body's rows.
            inner = self._lower_query(query.this) if isinstance(query.this, exp.Query) else None
            return self._lower_limit(inner, query) if inner is not None else None
        if isinstance(query, exp.SetOperation):
            left = self._lower_arm(query.this)
            self._note_recursion_base(query, left)
            right = self._lower_arm(query.expression)
            arm = right  # As lowered: BY NAME may read it through a reordering projection.
            origin = self._origin(query)
            unpaired, construct = False, None
            if query.args.get("by_name"):
                aligned = self._align_by_name(query, left, right)
                if isinstance(aligned, tuple):
                    left, right = aligned
                else:
                    unpaired, construct = True, aligned
            if unpaired:
                # The inputs' columns cannot be paired: the output is each name either input has, nothing known of it.
                names: dict[str, str] = {}
                for column in (*left.output_columns, *right.output_columns):
                    names.setdefault(column.name.lower(), column.name)
                output_columns = self._opaque_output_columns(names.values(), origin)
            else:
                output_columns = _pass_output_columns(left.output_columns, origin)
            self._set_outputs.update(output_columns)
            relation = ir.SetOperation(
                origin=self._placed(query), output_columns=output_columns, is_schema_complete=left.is_schema_complete and right.is_schema_complete,
                operator=_SET_OPERATORS[type(query)], left=left, right=right, distinct=bool(query.args.get("distinct")),
                unpaired=unpaired, recursive=self._is_recursion(query),
            )
            if construct is not None:
                self._unsupported.append((relation, construct))
            last = _last_select(query.this)
            position = marker_position(last) if last is not None else None
            if relation.operator != "union" and position is not None:
                self._set_operations.append((AttachmentSite(relation.operator.upper(), position[1], position[0], True), relation))
            limited = self._lower_limit(relation, query)
            self._register_column_markers(limited, query)
            # The query ending here, if any, is the last operand (`_add_query_site`):
            # its Hazards are reported at the site of the outermost query ending here.
            end = marker_position(query)
            operand, written = self._ending.pop(end[0], (None, None)) if end is not None else (None, None)
            last, owner = arm, relation  # Through INTERSECT, which binds first: `a UNION b INTERSECT c` ends with c.
            while isinstance(last, ir.SetOperation):
                last, owner = last.right, last
            if end is not None and operand is last:
                operator = owner.operator.upper() + ("" if owner.distinct else " ALL")
                whole = _ended_set_operation(query, end[0]) or query
                self._last_operands.append((AttachmentSite(_select_label(whole), end[1], end[0], True), last, operator))
            # The ORDER BY after the last operand sorts the whole result.
            self._add_query_site(query, limited, written, _set_operation_order(query, relation))
            return limited
        if not isinstance(query, exp.Select):
            return None
        return self._lower_select(query)

    def _note_recursion_base(self: IrParser, query: exp.SetOperation, base: ir.RelationExpr) -> None:
        """`query` is the body of a CTE or view being resolved: its left input,
        lowered, is the base case, which the recursive arm (lowered next) reads
        by name. A `BY NAME` set operation pairs columns by name, not position."""
        if query.args.get("by_name"):
            return
        for symbol in self._resolving:
            if _unwrap_query(symbol.body) is query:
                self._recursion_bases[symbol] = base

    def _is_recursion(self: IrParser, query: exp.SetOperation) -> bool:
        """Whether `query`, lowered, is the body of a CTE or view whose
        recursive arm read it: only then does the engine type its columns from
        the base case (a body that never reads itself is an ordinary set
        operation, whose arms are cast to a common type)."""
        return any(symbol in self._recursed and _unwrap_query(symbol.body) is query for symbol in self._resolving)

    def _lower_arm(self: IrParser, arm: exp.Query) -> ir.RelationExpr:
        """One input of a set operation; one that is not a SELECT or set
        operation (a VALUES list) lowers opaque, and is reported."""
        relation = self._lower_query(arm)
        if relation is None:
            relation = self._opaque_relation(arm)
            self._unsupported.append((relation, _unlowered_query(arm)))
        return relation

    def _align_by_name(
        self: IrParser, query: exp.SetOperation, left: ir.RelationExpr, right: ir.RelationExpr
    ) -> tuple[ir.RelationExpr, ir.RelationExpr] | str | None:
        """A DuckDB `UNION [ALL] BY NAME` as the positional one it means: each
        input is read as the output's columns in order, a column the input
        lacks as NULL. The output is the left input's columns, then the
        right's that the left lacks, names matching without regard to case,
        the left's spelling kept; a column in one input only is NULL on the
        other's rows, so no type is known of it and it may be NULL.

        Returns None where the pairing needs a fact missing (an input whose
        columns are not all known), else, when the form is not modelled, the
        construct to report: another set operator (DuckDB rejects them), a
        dialect other than DuckDB (Snowflake documents it too, with quoted
        names matched exactly), a CORRESPONDING or ON list, or a column name
        written twice in an input (DuckDB rejects that)."""
        operator = type(query).__name__.upper()
        if not isinstance(query, exp.Union):
            return f"{operator} BY NAME"
        if self.dialect != "duckdb":
            return f"UNION BY NAME in {self.dialect}"
        if query.args.get("on") or query.args.get("side") or query.args.get("kind"):
            return "UNION BY NAME with a mode or column list"
        if not (left.is_schema_complete and right.is_schema_complete):
            return None
        names = [[column.name.lower() for column in relation.output_columns] for relation in (left, right)]
        if any(len(set(side)) != len(side) for side in names):
            return "UNION BY NAME with a repeated column name"
        spelled = {column.name.lower(): column.name for column in (*right.output_columns, *left.output_columns)}
        output = [*names[0], *(name for name in names[1] if name not in names[0])]
        origin = self._origin(query)

        def read(relation: ir.RelationExpr, own: list[str]) -> ir.RelationExpr:
            if own == output:
                return relation
            by_name = {column.name.lower(): column for column in relation.output_columns}
            return ir.Project(
                origin=origin, is_schema_complete=True, input=relation,
                output_columns=tuple(
                    ir.OutputColumn(
                        origin=origin, name=spelled[name],
                        scalar_expr=ir.ColumnRef(origin=origin, column=by_name[name]) if name in by_name else ir.NullLiteral(origin=origin),
                    )
                    for name in output
                ),
            )

        return read(left, names[0]), read(right, names[1])

    def _lower_select(self: IrParser, select: exp.Select) -> ir.RelationExpr | None:
        source = _from_source(select)
        if source is None:
            # No FROM: the select list is evaluated once, over one row of no
            # columns, which an opaque relation limited to one row stands for.
            origin = self._origin(select)
            row = ir.OpaqueRelation(origin=origin, output_columns=(), is_schema_complete=True, description="no FROM")
            one_row = ir.Limit(origin=origin, output_columns=(), is_schema_complete=True, input=row, count=1)
            relation = self._lower_select_tail(_Lowered(one_row, ()), select)
        elif any(join.args.get("method") == "NATURAL" for join in _all_joins(select)):
            relation = self._opaque_relation(select, _selected_output_names(select))
        else:
            start = len(self._attachment_sites)
            lowered = self._lower_source(source)
            for join in select.args.get("joins") or ():
                lowered = self._lower_join(lowered, join)
            lowered = self._sampled(lowered, select)
            relation = self._lower_select_tail(lowered, select)
            self._name_orphan_joins(relation, start)
        return self._finish_select(relation, select)

    def _sampled(self: IrParser, lowered: _Lowered, select: exp.Select) -> _Lowered:
        """DuckDB's `USING SAMPLE` keeps some of the rows of the FROM clause's
        output, before WHERE and grouping (probed on DuckDB 2.0.0: `WHERE g = 1
        USING SAMPLE 10 ROWS` samples the table, then filters): a row subset."""
        sample = select.args.get("sample")
        if sample is None:
            return lowered
        relation = self._row_subset(lowered.relation, sample, sample)
        remapped = dict(zip(lowered.relation.output_columns, relation.output_columns))
        return _Lowered(relation, tuple(replace(binding, column=remapped[binding.column]) for binding in lowered.bindings))

    def _name_orphan_joins(self: IrParser, relation: ir.RelationExpr, start: int) -> None:
        """A SELECT that lowered opaque discards the joins written inside it
        (`start`: the attachment sites before it). Each is named after the
        construct that made the SELECT opaque, so a join that is no part of the
        program is reported under it (`unproved_join`); `parse` keeps those
        that are still unreachable at the end."""
        if not isinstance(relation, ir.OpaqueRelation):
            return
        construct = next((construct for node, construct in reversed(self._unsupported) if node is relation), None)
        if construct is not None:
            self._orphan_joins.extend((node, construct) for _, node in self._attachment_sites[start:] if isinstance(node, ir.Join))

    def _finish_select(self: IrParser, relation: ir.RelationExpr, select: exp.Select) -> ir.RelationExpr:
        relation = self._lower_limit(relation, select)
        self._register_column_markers(relation, select)
        self._add_query_site(select, relation, select, self._sort_keys.get(id(select)))
        return relation

    def _lower_limit(self: IrParser, relation: ir.RelationExpr, query: exp.Query) -> ir.RelationExpr:
        limit = query.args.get("limit")
        if limit is None and query.args.get("offset") is None:
            return relation
        count = None
        if limit is not None:
            expression = limit.args.get("expression") if isinstance(limit, exp.Limit) else limit.args.get("count")
            options = limit.args.get("limit_options")
            hard_bound = options is None or not any(options.args.get(key) for key in ("percent", "with_ties"))
            if hard_bound and isinstance(expression, exp.Literal) and expression.is_int:
                count = int(expression.this)
        origin = self._origin(query)
        return ir.Limit(origin=origin, output_columns=_pass_output_columns(relation.output_columns, origin), is_schema_complete=relation.is_schema_complete, input=relation, count=count)


def _set_operation_order(query: exp.SetOperation, relation: ir.SetOperation) -> tuple[ir.OutputColumn, ...] | None:
    """The ORDER BY of a set operation as its output columns: a name, the
    first operand's, or a position. None when a key is anything else."""
    order = query.args.get("order")
    if order is None:
        return ()
    outputs = relation.output_columns
    names = [column.name.lower() for column in outputs]
    keys: list[ir.OutputColumn] = []
    for ordered in order.expressions:
        expression = ordered.this if isinstance(ordered, exp.Ordered) else ordered
        match expression:
            case exp.Literal(is_int=True) if 1 <= int(expression.this) <= len(outputs):
                keys.append(outputs[int(expression.this) - 1])
            case exp.Column(table="") if names.count(expression.name.lower()) == 1:
                keys.append(outputs[names.index(expression.name.lower())])
            case _:
                return None
    return tuple(keys)


def _last_select(query: Expr) -> exp.Select | None:
    """The Select a set operation's left input ends with."""
    while True:
        unwrapped = _unwrap_query(query) if isinstance(query, exp.Query) else None
        match unwrapped:
            case exp.SetOperation():
                query = unwrapped.expression
            case exp.Select():
                return unwrapped
            case _:
                return None


_SET_OPERATORS: dict[type[Expr], ir.SetOperator] = {exp.Union: "union", exp.Intersect: "intersect", exp.Except: "except"}
