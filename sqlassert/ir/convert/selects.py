"""The select list: star expansion, set-returning calls, the projection and its
output columns, and ORDER BY keys."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING

from sqlglot import Expr, exp

from sqlassert import functions, ir
from sqlassert.provenance import Origin
from sqlassert.sql_parse import grouping
from sqlassert.ir.convert.shared import (
    _Binding, _Lowered, _pass_output_columns, _unsupported_grouping, _set_returning_calls, _schema_path, _projection_star, _Carried, _renamed,
    _star_only, _only_star, _selected_output_names, _row_number_window,
)

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Selects:
    def _expand_stars(self: IrParser, items: list[Expr], lowered: _Lowered, *, grouped: bool) -> tuple[list[Expr], str | None] | None:
        """`items` with each star (`*`, `t.*`, with the dialect's
        `star_modifiers`) as the columns it selects, when every input column is
        known (`_star_expansion`); and why a star stayed one item although
        they are, which the caller reports. Each star expands on its own: one
        that cannot is an opaque item beside the others' columns. Not a
        modified one: its modifiers cannot be honoured, so which names the
        select outputs (an excluded or renamed column is no longer, or now, a
        name another item may repeat) is unknown, and the select is opaque
        (None). A star in a GROUP BY select is left as it is."""
        stars = [star for item in items if (star := _projection_star(item)) is not None]
        modifiers = {_MODIFIERS.get(key, key) for star in stars for key, value in star.args.items() if value}
        if modifiers and (not modifiers <= set(self.semantics.star_modifiers) or grouped or not lowered.relation.is_schema_complete):
            return None
        if not lowered.relation.is_schema_complete:
            return items, None  # Connection Warnings say which columns are missing.
        if grouped:
            return items, _GROUPED_STAR
        expanded: list[Expr] = []
        unexpanded = None
        renamed = False
        for item in items:
            star = _projection_star(item)
            columns = None if star is None else _star_expansion(item, star, lowered, exact=self.semantics.case_sensitive_names)
            if columns is None:
                expanded.append(item)
            elif isinstance(columns, str):
                assert star is not None
                if any(star.args.values()):
                    return None
                expanded.append(item)
                unexpanded = unexpanded or columns
            else:
                expanded.extend(columns[0])
                renamed |= columns[1]
        if renamed and any(not isinstance(item, exp.Alias | exp.Column) for item in expanded):
            return None  # A downstream SELECT may see DuckDB's generated names, which a renamed column may repeat.
        return expanded, unexpanded

    def _lower_select_tail(self: IrParser, lowered: _Lowered, select: exp.Select) -> ir.RelationExpr:
        if select.args.get("laterals"):
            # Hive and Spark's LATERAL VIEW repeats each row per generated value.
            opaque = self._opaque_relation(select, _selected_output_names(select))
            self._unsupported.append((opaque, "LATERAL VIEW"))
            return opaque
        keys = grouping(select)
        items = select.expressions
        unexpanded = None
        if any(isinstance(item, exp.Apply) or item.find(exp.Columns) for item in items):
            # ClickHouse's `* APPLY(f)` and COLUMNS('re'), DuckDB's COLUMNS(...):
            # which columns, and how many, the data's names decide.
            opaque = self._opaque_relation(select)
            self._unsupported.append((opaque, "a modified star projection"))
            return opaque
        if any(_projection_star(item) is not None for item in items):
            expansion = self._expand_stars(items, lowered, grouped=keys is not None)
            if expansion is None:
                opaque = self._opaque_relation(select)
                self._unsupported.append((opaque, "a modified star projection"))
                return opaque
            items, unexpanded = expansion
        calls = [call for item in items for call in _set_returning_calls(item, self.dialect)]
        if calls:
            if keys is not None or isinstance(select.args.get("qualify"), exp.Qualify) or (
                select.args.get("distinct") is not None and select.args["distinct"].args.get("on") is not None
            ):
                # Evaluated after grouping or a window: not modelled.
                opaque = self._opaque_relation(select, _selected_output_names(select))
                self._unsupported.append((opaque, "a set-returning function beside GROUP BY, QUALIFY or DISTINCT ON"))
                return opaque
            lowered = self._fan_out(lowered, calls, self._origin(select))
        if keys is not None:
            relation = self._qualified(self._lower_aggregate(lowered, select, keys), select, items, grouped=True)
            distinct = select.args.get("distinct")
            if relation is not None and distinct is not None and distinct.args.get("on") is not None:
                # DISTINCT ON keeps one group per key, by an ORDER BY not modelled:
                # it drops groups, keeping every fact of the ones left.
                origin = self._origin(distinct)
                relation = ir.Filter(
                    origin=origin, output_columns=_pass_output_columns(relation.output_columns, origin),
                    is_schema_complete=True, input=relation,
                    predicate=ir.OpaqueExpression(origin=origin, description=distinct.sql(dialect=self.dialect)),
                )
        elif select.args.get("distinct") is not None and select.args["distinct"].args.get("on") is not None:
            relation = self._lower_distinct_on(lowered, select, items, select.args["distinct"].args["on"])
        elif select.args.get("distinct") is not None:
            relation = self._qualified(self._lower_distinct(lowered, select, items), select, items, grouped=False)
        elif isinstance(select.args.get("qualify"), exp.Qualify):
            relation = self._lower_qualify(lowered, select, items, select.args["qualify"])
        else:
            if select.args.get("where") is not None:
                lowered = self._filter(lowered, select.args["where"])
            if _star_only(select) and (not lowered.relation.is_schema_complete or not any(binding.shadowed for binding in lowered.bindings)):
                relation = lowered.relation  # Exact whatever the columns are called.
                unexpanded = None
            else:
                lowered, _ = self._join_scalar_subqueries(lowered, items)
                relation = self._project(lowered, items, self._placed(select))
        if relation is None:
            opaque = self._opaque_relation(select, _selected_output_names(select))
            self._unsupported.append((opaque, _unsupported_grouping(select) or _unsupported_select(select, items, unexpanded)))
            return opaque
        if unexpanded is not None:
            self._unsupported.append((relation, unexpanded))
        self._sort_keys[id(select)] = self._resolve_order(select, items, lowered.bindings, relation)
        return relation

    def _resolve_order(
        self: IrParser, select: exp.Select, projections: list[Expr], bindings: tuple[_Binding, ...], relation: ir.RelationExpr
    ) -> tuple[ir.OutputColumn, ...] | None:
        """Each ORDER BY key as a column of the stage it sorts (see
        `IrConversionResult.sort_keys`): a selected column by its name or position, else
        the column a name binds, qualifier and schema included."""
        order = select.args.get("order")
        if order is None:
            return ()
        distinct = select.args.get("distinct")
        if distinct is not None and distinct.args.get("on") is not None:
            return None  # Its ORDER BY picks the row each group keeps.
        scope = relation.input if isinstance(relation, ir.Project) else relation
        outputs = relation.output_columns
        items = [item for item in projections if not isinstance(item, exp.Star)]
        keys: list[ir.OutputColumn] = []
        for ordered in order.expressions:
            expression = ordered.this if isinstance(ordered, exp.Ordered) else ordered
            key: ir.OutputColumn | None = None
            match expression:
                case exp.Column(table="") if len(items) == len(outputs) and [item.alias_or_name.lower() for item in items].count(expression.name.lower()) == 1:
                    names = [item.alias_or_name.lower() for item in items]
                    key = _in_scope(outputs[names.index(expression.name.lower())], scope)
                case exp.Literal(is_int=True) if len(items) == len(outputs) and 1 <= int(expression.this) <= len(outputs):
                    key = _in_scope(outputs[int(expression.this) - 1], scope)
                case exp.Column():
                    schema, name = _schema_path(expression), expression.name.lower()
                    bound = [
                        binding for binding in bindings
                        if binding.name == name and (binding.qualifier == expression.table.lower() if expression.table else not binding.shadowed)
                        and (not schema or binding.schema == schema)
                    ]
                    if len(bound) == 1 and _renamed(bindings, expression.table.lower(), schema, name) is None:
                        key = _carrying(bound[0].column, scope)
                case _:
                    pass
            if key is None:
                return None
            keys.append(key)
        return tuple(keys)

    def _fan_out(self: IrParser, lowered: _Lowered, calls: list[Expr], origin: Origin) -> _Lowered:
        """A select list's set-returning calls repeat each input row once per
        value they return (none for none; several are zipped, padded with
        NULL): a cross join with an opaque relation of their values. The rows
        keep no key, the input's other columns keep their facts, and each
        call's value is that relation's column, no function of its arguments."""
        names = tuple(f"value{index}" for index in range(len(calls)))
        values = ir.OpaqueRelation(
            origin=origin, output_columns=self._opaque_output_columns(names, origin), is_schema_complete=True,
            description="rows of " + ", ".join(call.sql(dialect=self.dialect) for call in calls),
        )
        input_columns = lowered.relation.output_columns + values.output_columns
        output_columns = _pass_output_columns(input_columns, origin)
        remapped = dict(zip(input_columns, output_columns))
        join = ir.Join(
            origin=origin, output_columns=output_columns, is_schema_complete=lowered.relation.is_schema_complete,
            kind="cross", left=lowered.relation, right=values, predicate=None,
        )
        bindings = [replace(binding, column=remapped[binding.column]) for binding in lowered.bindings]
        for call, column in zip(calls, values.output_columns):
            qualifier = f"{_SET_RETURNING_QUALIFIER}{len(self._set_returning_values)}"
            self._set_returning_values[id(call)] = qualifier
            bindings.append(_Binding(qualifier, _SET_RETURNING_QUALIFIER, remapped[column]))
        return _Lowered(join, tuple(bindings))

    def _project(self: IrParser, lowered: _Lowered, items: list[Expr], origin: Origin) -> ir.Project:
        output_columns = self._selected_output_columns(items, lowered)
        return ir.Project(origin=origin, output_columns=output_columns, is_schema_complete=True, input=lowered.relation)

    def _selected_output_columns(self: IrParser, items: list[Expr], lowered: _Lowered) -> tuple[ir.OutputColumn, ...]:
        columns = []
        for item in items:
            expression = item.this if isinstance(item, exp.Alias) else item
            value = self._lower_expression(expression, lowered.bindings, schema_complete=lowered.relation.is_schema_complete)
            columns.append(self._output_column(item, expression, value))
        self._state_row_numbers(items, columns)
        return tuple(columns)

    def _output_column(self: IrParser, item: Expr, expression: Expr, value: ir.ScalarExpr) -> ir.OutputColumn:
        """The output column of a select item (`value` is `expression` lowered).
        It has no declared type: it has its expression's (`rules/value_typing.py`),
        whether it is a projected item or a grouping key. Only the declared
        SQL type of a CAST, window or fixed-result call is recorded, for the
        hazards that compare declared types (`_declared_type`)."""
        column = ir.OutputColumn(origin=self._placed(item), name=item.alias_or_name, scalar_expr=value)
        while isinstance(expression, exp.Paren):
            expression = expression.this
        kind: exp.DataType | None = None
        match expression:
            case exp.Cast():
                kind = expression.to
            case exp.Window() if _row_number_window(expression) is not None:
                kind = exp.DataType.build("BIGINT", dialect=self.dialect)
            case _:
                kind = functions.result_type(self.dialect, expression)
        if kind is not None:
            self._declared_types[column] = kind
        return column


def _unsupported_select(select: exp.Select, items: list[Expr], star: str | None) -> str:
    """The QUALIFY or DISTINCT ON form that makes `select` opaque, else the
    clauses it is written with: one of them is not modelled in this form.
    `star` is why a star stayed one item although its columns are known."""
    qualify = select.args.get("qualify")
    distinct = select.args.get("distinct")
    clause = "DISTINCT ON" if distinct is not None and distinct.args.get("on") is not None else "QUALIFY" if isinstance(qualify, exp.Qualify) else None
    if clause is not None and grouping(select) is None:
        if select.args.get("having") is not None:
            return f"{clause} with HAVING"
        if _only_star(items):
            return star or f"{clause} on SELECT * over columns not all known"
        return f"{clause} beside an aggregate without GROUP BY"
    if star is not None and _only_star(items):
        return star
    clauses = [
        name for key, name in (("distinct", "DISTINCT"), ("group", "GROUP BY"), ("having", "HAVING"), ("qualify", "QUALIFY"))
        if select.args.get(key)
    ]
    if any(_projection_star(item) is not None for item in select.expressions):
        clauses.append("*")
    return f"this SELECT form ({', '.join(clauses)})" if clauses else "this SELECT form"
# A star's modifier by its SQLGlot argument (`DialectSemantics.star_modifiers`).
_MODIFIERS = {"except_": "except"}
# The constructs a star that stays one select item is reported as.
_UNNAMEABLE_STAR = "a star whose columns cannot each be named unambiguously"
_GROUPED_STAR = "a star in a GROUP BY select"


# A set-returning call's value binding: no SQL name can match it.
_SET_RETURNING_QUALIFIER = "\0rows"


def _in_scope(column: ir.OutputColumn, scope: ir.RelationExpr) -> ir.OutputColumn | None:
    """`column` as a column of `scope`: itself, or the input column it passes on."""
    if column in scope.output_columns:
        return column
    match column.scalar_expr:
        case ir.ColumnRef(column=upstream) if upstream in scope.output_columns:
            return upstream
        case _:
            return None


def _carrying(column: ir.OutputColumn, scope: ir.RelationExpr) -> ir.OutputColumn | None:
    """The one column of `scope` that passes `column` on, through any stages."""
    found = []
    for candidate in scope.output_columns:
        current = candidate
        while current is not column and isinstance(current.scalar_expr, ir.ColumnRef):
            current = current.scalar_expr.column
        if current is column:
            found.append(candidate)
    return found[0] if len(found) == 1 else None


def _star_expansion(item: Expr, star: exp.Star, lowered: _Lowered, *, exact: bool = False) -> tuple[list[Expr], bool] | str:
    """The select items a star stands for, one per column in the input's
    order, and whether any is renamed; else why it stays one item.

    Each item is written as its column's qualified name and carries the
    column itself (`_Carried`), which its lowering binds: a derived table's
    repeat, which no name reaches, is carried on to the next relation so.
    Modifiers act on the star's own columns, each named by exactly one of
    them (spelled exactly as declared where names are case-sensitive,
    `exact`), never by a name an engine may have given a repeat, nor by
    `q.c` where `q` also names one of them (Spark's `* EXCEPT (s.f)` drops a
    field of the struct `s`)."""
    bindings = lowered.bindings
    if isinstance(item, exp.Column):
        # `a.*` selects all of a's columns, a USING column's own side included.
        schema = _schema_path(item)
        bindings = tuple(b for b in bindings if b.qualifier == item.table.lower() and (not schema or b.schema == schema))
    else:
        bindings = tuple(b for b in bindings if not b.shadowed)  # A USING column once, where `_merge_using` put it.
    covered = {b.column for b in lowered.bindings}
    if not bindings or any(b.name == "*" for b in bindings) or not all(column in covered for column in lowered.relation.output_columns):
        return _UNNAMEABLE_STAR

    def find(spelled: str, qualifier: str = "", schema: str = "") -> int | None:
        name = spelled.lower()
        if _renamed(bindings, qualifier, schema, name) is not None or (qualifier and any(b.name == qualifier for b in bindings)):
            return None  # May be a name the engine gave a repeated column, or a struct's field.
        found = [index for index, b in enumerate(bindings) if _named((b,), qualifier or b.qualifier, name, schema)]
        if len(found) != 1 or (exact and bindings[found[0]].column.name != spelled):
            return None
        return found[0]

    def star_column(column: Expr) -> int | None:
        return find(column.name, column.table.lower(), _schema_path(column)) if isinstance(column, exp.Column) else None

    excluded = {star_column(column) for column in star.args.get("except_") or ()}
    replaced = {find(alias.alias): alias for alias in star.args.get("replace") or ()}
    renamed = {star_column(alias.this): alias.args.get("alias") for alias in star.args.get("rename") or ()}
    if (
        star.args.get("ilike") or None in excluded or None in replaced or None in renamed
        or len(excluded) != len(star.args.get("except_") or ()) or len(replaced) != len(star.args.get("replace") or ())
        or len(renamed) != len(star.args.get("rename") or ())
        or any(not isinstance(target, exp.Identifier) for target in renamed.values())
        or excluded & replaced.keys() or excluded & renamed.keys() or replaced.keys() & renamed.keys()
    ):
        return _UNNAMEABLE_STAR
    columns: list[Expr] = []
    for index, binding in enumerate(bindings):
        if index in excluded:
            continue
        expression = replaced.get(index)
        if expression is None:
            catalog, _, db = binding.schema.rpartition(".")
            expression = exp.column(binding.column.name, binding.qualifier, db or None, catalog or None, quoted=True)
            expression.meta["star"] = _Carried(binding.column)  # Also `_partition_plan`: a name it writes may be this column's.
        if (target := renamed.get(index)) is not None:
            expression = exp.Alias(this=expression, alias=target.copy())
        columns.append(expression)
    return (columns, bool(renamed)) if columns else _UNNAMEABLE_STAR  # No column left is no select item.


def _named(bindings: Iterable[_Binding], qualifier: str, name: str, schema: str) -> list[_Binding]:
    """The bindings a column written `schema.qualifier.name` reads."""
    return [b for b in bindings if b.qualifier == qualifier and b.name == name and (not schema or b.schema == schema)]
