"""Symbol discovery before lowering: each query's scope of tables, views and
CTEs, the relations Foreign Key markers reference, and the columns each
source is required to have."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.provenance import Origin, SQL
from sqlassert.sql_parse import column_markers
from sqlassert.ir.convert.shared import (
    _Symbol, _placed, _source_line, _subquery_conjunct, _filter_conjuncts, _direct_sources, _flattened, _join_levels, _aliased_join, _is_named_table,
    _column_aliases, _qualified_name, _unwrap_query, _arg, _scalar_subqueries, _star_only,
)

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Scopes:
    def _discover_marker_targets(self: IrParser, query: exp.Query, scope: dict[str, _Symbol]) -> None:
        """The relation each Foreign Key marker on `query` references."""
        for marker in column_markers(query):
            if marker.referenced_relation is not None:
                origin = Origin.marked(marker.referenced_relation, marker.span)
                target = self._symbol_for_name(marker.referenced_relation, scope, origin)
                self._marker_targets[id(marker)] = target
                self._require_undeclared(target, marker.referenced_columns)

    def _discover_query(self: IrParser, query: exp.Query, inherited_scope: dict[str, _Symbol]) -> None:
        if id(query) in self._query_scopes:
            return

        scope = dict(inherited_scope)
        with_clause = _arg(query, "with")
        if with_clause is not None:
            bodies = []
            recursive = bool(with_clause.args.get("recursive"))
            forward = recursive and self.dialect != "duckdb"
            for cte in with_clause.expressions:
                body = _unwrap_query(cte.this)
                duckdb_recursive = recursive and not forward and isinstance(body, exp.Union)
                if not forward:
                    if duckdb_recursive and isinstance(body, exp.Union):
                        # The seed is outside the recursive name's scope.
                        seed = _unwrap_query(body.this)
                        if seed is not None and _arg(body, "with") is None:
                            self._discover_query(seed, scope)
                    elif body is not None:
                        self._discover_query(body, scope)
                symbol = _Symbol(
                    name=cte.alias,
                    role=ir.RelationRole.CTE,
                    origin=_placed(Origin(SQL, lambda cte=cte, dialect=self.dialect: cte.sql(dialect=dialect)), cte.args.get("alias")),
                    body=cte.this if body is not None else None,
                    column_aliases=_column_aliases(cte),
                )
                scope[cte.alias.lower()] = symbol
                self._symbols.append(symbol)
                if forward and body is not None:
                    bodies.append(body)
                elif duckdb_recursive and body is not None:
                    self._discover_query(body, scope)
            for body in bodies:
                self._discover_query(body, scope)

        self._query_scopes[id(query)] = scope
        if isinstance(query, exp.Subquery):
            # A parenthesised query: its body is what lowers (`_lower_query`).
            inner = _unwrap_query(query)
            if inner is not None:
                self._discover_query(inner, scope)
            return
        if isinstance(query, exp.SetOperation):
            # SQLGlot 30 wraps a nested set operation in a Subquery.
            for side in (query.this, query.expression):
                inner = _unwrap_query(side)
                if inner is not None:
                    self._discover_query(inner, scope)
            self._discover_marker_targets(query, scope)
            return
        if not isinstance(query, exp.Select):
            return

        sources = _direct_sources(query)
        by_qualifier: dict[str, list[Expr]] = {}
        for source in [*sources, *(hidden for source in sources for hidden in _hidden_sources(source))]:
            self._source_required.setdefault(id(source), set())
            self._source_expressions[id(source)] = source
            qualifier = source.alias_or_name.lower()
            if qualifier:
                by_qualifier.setdefault(qualifier, []).append(source)
            if _is_named_table(source):
                symbol = self._symbol_for_table(source, scope)
                self._table_symbols[id(source)] = symbol
            elif isinstance(source, exp.Subquery):
                body = _unwrap_query(source)
                if body is not None:
                    self._discover_query(body, scope)

        for column in query.find_all(exp.Column):
            if isinstance(column.this, exp.Star):
                continue  # `a.*` selects a's columns; SQLGlot parses it as a column named `*`.
            if column.table:
                matching = by_qualifier.get(column.table.lower(), ())
                for source in matching:
                    self._require(source, column.name)
            elif len(sources) == 1 and column.find_ancestor(exp.Select) is query:
                # An unqualified column in a nested query belongs to that query's scope.
                self._require(sources[0], column.name)

        for joins, level in _join_levels(query):
            for join in joins:
                for identifier in join.args.get("using") or ():
                    for source in level:
                        self._require(source, identifier.name)

        if len(sources) == 1 and _star_only(query):
            for marker in column_markers(query):
                for column in (*marker.columns, *marker.dependent):
                    self._require(sources[0], column)

        self._discover_marker_targets(query, scope)

        where = query.args.get("where")
        for conjunct in _filter_conjuncts(where.this) if where is not None else ():
            matched = _subquery_conjunct(conjunct, self.dialect)
            if matched is not None:
                self._discover_query(matched[1], scope)
        for expression in (*(_filter_conjuncts(where.this) if where is not None else ()), *query.expressions):
            for subquery in _scalar_subqueries(expression):
                if isinstance(subquery.this, exp.Select):
                    self._discover_query(subquery.this, scope)

    def _symbol_for_table(self: IrParser, table: exp.Table, scope: dict[str, _Symbol]) -> _Symbol:
        symbol = self._symbol_for_name(_qualified_name(table), scope, Origin(SQL, lambda dialect=self.dialect: table.sql(dialect=dialect)))
        if symbol.first_line is None:
            symbol.first_line = _source_line(table)
        return symbol

    def _symbol_for_name(self: IrParser, name: str, scope: dict[str, _Symbol], origin: Origin) -> _Symbol:
        key = name.lower()
        if key in scope:
            return scope[key]
        symbol = self._global_symbols.get(key)
        if symbol is None:
            symbol = _Symbol(name=name, role=ir.RelationRole.TABLE, origin=origin)
            self._global_symbols[key] = symbol
            self._symbols.append(symbol)
        return symbol

    def _require_undeclared(self: IrParser, symbol: _Symbol, columns: Iterable[str]) -> None:
        """Referenced columns become columns of an undeclared table only: a
        declared relation's schema is never widened by a reference to it."""
        if symbol.role is ir.RelationRole.TABLE and symbol.statement is None:
            symbol.required_columns.update(columns)

    def _require(self: IrParser, source: Expr, column: str) -> None:
        self._source_required.setdefault(id(source), set()).add(column)
        if _is_named_table(source) and column.lower() not in {name.lower() for name in _column_aliases(source)}:
            symbol = self._table_symbols[id(source)]
            # A declared table's columns are its CREATE's: a reference never widens them.
            if not (symbol.role is ir.RelationRole.TABLE and symbol.statement is not None):
                symbol.required_columns.add(column)

    def _propagate_required_columns(self: IrParser) -> None:
        """Push requested output columns through star-only view/CTE/subquery bodies."""
        changed = True
        while changed:
            before = sum(len(symbol.required_columns) for symbol in self._symbols) + sum(len(columns) for columns in self._source_required.values())
            for symbol in self._symbols:
                body = _unwrap_query(symbol.body)
                if isinstance(body, exp.Select) and _star_only(body):
                    sources = _direct_sources(body)
                    if len(sources) == 1:
                        aliases = {name.lower() for name in symbol.column_aliases}
                        for column in symbol.required_columns:
                            if column.lower() not in aliases:
                                self._require(sources[0], column)
            for source_id, columns in tuple(self._source_required.items()):
                source = self._source_expressions[source_id]
                body = _unwrap_query(source) if isinstance(source, exp.Subquery) else None
                if isinstance(body, exp.Select) and _star_only(body):
                    nested_sources = _direct_sources(body)
                    if len(nested_sources) == 1:
                        aliases = {name.lower() for name in _column_aliases(source)}
                        for column in columns:
                            if column.lower() not in aliases:
                                self._require(nested_sources[0], column)
            after = sum(len(symbol.required_columns) for symbol in self._symbols) + sum(len(columns) for columns in self._source_required.values())
            changed = after != before


def _hidden_sources(source: Expr) -> list[Expr]:
    """The sources inside an aliased parenthesized join, at any depth: their
    names are visible only inside it."""
    nested = _aliased_join(source)
    if nested is None:
        return []
    inner = _flattened([nested[0], *(join.this for join in nested[1])])
    return [*inner, *(hidden for source in inner for hidden in _hidden_sources(source))]
