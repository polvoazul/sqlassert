"""FROM sources: named relations and their aliases, derived tables, recursive
references, VALUES lists, and table functions."""

from __future__ import annotations

import re
from collections.abc import Iterable, Set
from dataclasses import replace
from typing import TYPE_CHECKING

from sqlglot import Expr, exp

from sqlassert import ir
from sqlassert.declared_types import declared_typing
from sqlassert.ir.names import repeated_names
from sqlassert.properties import EnumeratedDomain, NonNullColumn, UniqueSet
from sqlassert.provenance import Origin
from sqlassert.sql_parse import literal_value
from sqlassert.ir.convert.shared import (
    _Symbol, _Binding, _Lowered, _nested_join, _aliased_join, _is_named_table, _column_aliases, _unlowered_query, _schema_path,
)

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Sources:
    def _lower_source(self: IrParser, source: Expr) -> _Lowered:
        if any(source.args.get(key) for key in ("pivots", "sample", "version", "changes")):
            relation = self._opaque_relation(source, self._source_required.get(id(source), set()))
            self._unsupported.append((relation, _unsupported_modifier(source)))
            return self._alias(relation, source.alias_or_name, self._placed(source))
        if _is_named_table(source):
            symbol = self._table_symbols[id(source)]
            alias_name = source.alias or source.name
            # An unaliased table may be named with its schema: `s1.t.k`.
            schema = "" if source.alias else _schema_path(source)
            if symbol in self._resolving:
                if symbol.role is ir.RelationRole.VIEW:
                    self._report_cycle(symbol, source)
                recursive = self._recursive_relation(symbol, source)
                return self._alias(recursive, alias_name, self._placed(source), schema)
            return self._alias(self._resolve_symbol(symbol), alias_name, self._placed(source), schema, _column_aliases(source))

        nested = _nested_join(source) or _aliased_join(source)
        if nested is not None:
            first, joins = nested
            lowered = self._lower_source(first)
            for join in joins:
                lowered = self._lower_join(lowered, join)
            return lowered if source.alias == "" else self._alias_join(lowered, source)

        if isinstance(source, exp.Subquery):
            relation = self._lower_query(source)
            if relation is not None:
                # DuckDB allows an unaliased FROM subquery; nothing can qualify
                # a column by its name, so a placeholder serves.
                return self._alias(relation, source.alias or "subquery", self._placed(source), column_aliases=_column_aliases(source))

        if isinstance(source, exp.Values):
            values = self._lower_values(source)
            if values is not None:
                return self._alias(values, source.alias_or_name, self._placed(source))

        columns = self._table_function_columns(source)
        if columns is not None:
            return self._lower_table_function(source, columns)
        opaque = self._opaque_relation(source, self._source_required.get(id(source), set()))
        self._unsupported.append((opaque, _unsupported_source(source) or _unlowered_source(source)))
        return self._alias(opaque, source.alias_or_name or "opaque", self._placed(source))

    def _table_function_columns(self: IrParser, source: Expr) -> tuple[str, ...] | None:
        """The columns a table function or UNNEST in FROM returns, when the
        dialect fixes them (`DialectSemantics.table_functions`); None for any
        other source and for a call whose columns are not known."""
        name = _table_function_name(source, self.dialect)
        columns = None if name is None else dict(self.semantics.table_functions).get(name)
        # An alias column list longer than the columns claimed says the call
        # returns more (an UNNEST of a map, or of an array of rows).
        return None if columns is None or len(_column_aliases(source)) > len(columns) else columns

    def _lower_table_function(self: IrParser, source: Expr, columns: tuple[str, ...]) -> _Lowered:
        """A table function or UNNEST in FROM with known columns: rows nothing
        is known of (how many, or what they hold) under those columns, so
        no key, dependency or type of theirs, and no fact of the input a join
        repeats it onto, is lost. The alias's column list names the leading
        columns; an alias alone names the one column of a function the dialect
        says it names (`DialectSemantics.alias_named_table_functions`)."""
        origin = self._placed(source)
        name = _table_function_name(source, self.dialect)
        assert name is not None
        names = _column_aliases(source) or ((source.alias,) if name in self.semantics.alias_named_table_functions and source.alias else ())
        relation = ir.OpaqueRelation(
            origin=origin, is_schema_complete=True, description=source.sql(dialect=self.dialect),
            output_columns=tuple(
                ir.OutputColumn(origin=origin, name=column, scalar_expr=ir.OpaqueExpression(origin=origin, description=f"{name}() column {column}"))
                for column in columns
            ),
        )
        return self._alias(relation, source.alias_or_name or name, origin, column_aliases=names)

    def _reads_left(self: IrParser, source: Expr, left: _Lowered) -> bool:
        """Whether `source`, a table function or UNNEST, has an argument that
        reads a column of `left`. Only a plain column counts: a subquery or
        lambda in the call may name a column of its own, so it says nothing."""
        if isinstance(source, exp.Unnest):
            arguments = list(source.expressions)
        elif isinstance(source, exp.Table) and isinstance(source.this, exp.Func):
            arguments = [source.this]
        else:
            return False
        if any(argument.find(exp.Lambda, exp.Query) is not None for argument in arguments):
            return False
        for argument in arguments:
            for column in argument.find_all(exp.Column):
                value = self._lower_expression(column, left.bindings, schema_complete=left.relation.is_schema_complete)
                if isinstance(value, ir.ColumnRef) and value.column in left.relation.output_columns:
                    return True
        return False

    def _alias_join(self: IrParser, lowered: _Lowered, source: Expr) -> _Lowered:
        """`(a JOIN b ...) AS x`: a relation of its own, which hides the names
        of a and b and has each of their columns under its own name, in the
        order of a star over the join (a USING column once). Like any derived
        table it names the first of a repeated name only (`_aliased_outputs`);
        every name is opaque when a source's columns are not all known."""
        origin = self._origin(source)
        join = lowered.relation
        star = [binding.column for binding in lowered.bindings if not binding.shadowed]
        relation = join
        if not join.is_schema_complete:
            outputs = tuple(
                ir.OutputColumn(origin=origin, name=column.name, scalar_expr=ir.OpaqueExpression(origin=origin, description=f"{source.alias}.{column.name}"))
                for column in join.output_columns
            )
            relation = ir.Project(origin=origin, output_columns=outputs, is_schema_complete=False, input=join)
        elif len(star) != len(join.output_columns):
            # A USING join: its columns are those a star selects.
            outputs = tuple(ir.OutputColumn(origin=origin, name=column.name, scalar_expr=ir.ColumnRef(origin=origin, column=column)) for column in star)
            relation = ir.Project(origin=origin, output_columns=outputs, is_schema_complete=True, input=join)
        return self._alias(relation, source.alias, origin, column_aliases=_column_aliases(source))

    def _lower_values(self: IrParser, values: exp.Values) -> ir.ValuesList | None:
        """`(VALUES (...), ...) AS t (a, ...)`: rows of literals, stated as
        Knowledge of its columns. A column is non-null when no row holds NULL
        there; its Enumerated Domain is its values, up to `_VALUES_DOMAIN_ROWS`
        rows (past that, a closed set is more noise than fact); it is a Unique
        Set when no two of its values may compare equal (`1` and `1.0` may,
        and `'a'` and `'A'` unless text compares by identity), and so are all
        columns together when no two rows may. A column with any other
        expression states nothing. A column of literals alone has the type
        its literals give it (`_values_type`); one with an expression has
        none. Without column names it stays opaque."""
        from sqlassert.rules.domain import _may_coincide

        alias = values.args.get("alias")
        names = [column.name for column in alias.columns] if isinstance(alias, exp.TableAlias) else []
        rows = [row.expressions if isinstance(row, exp.Tuple) else [row] for row in values.expressions]
        if not names or not rows or any(len(row) != len(names) for row in rows):
            return None
        origin = self._origin(values)
        literal_rows: list[list[ir.LiteralValue | None]] = [
            [None if isinstance(item, exp.Null) else literal_value(item) for item in row] for row in rows
        ]
        literal_columns = [
            all(isinstance(row[index], exp.Null) or literal_value(row[index]) is not None for row in rows) for index in range(len(names))
        ]
        columns = tuple(
            self._values_column(
                ir.OutputColumn(origin=origin, name=name, scalar_expr=ir.OpaqueExpression(origin=origin, description=f"VALUES column {name}")),
                [row[index] for row in literal_rows] if literal_columns[index] else None,
            )
            for index, name in enumerate(names)
        )
        binary = self.semantics.text_is_binary

        def distinct(items: list[ir.LiteralValue | None]) -> bool:
            # NULL equals nothing, so it never repeats (a lax Unique Set).
            known = [item for item in items if item is not None]
            return all(not _may_coincide(first, second, binary) for index, first in enumerate(known) for second in known[index + 1:])

        for index, column in enumerate(columns):
            if not literal_columns[index]:
                continue  # Some value is an expression: nothing is stated.
            written = [row[index] for row in rows]
            items = [row[index] for row in literal_rows]
            if not any(isinstance(item, exp.Null) for item in written):
                self._knowledge.append(NonNullColumn(column=column))
            present = frozenset(item for item in items if item is not None)
            if present and len(rows) <= _VALUES_DOMAIN_ROWS:
                self._knowledge.append(EnumeratedDomain(column=column, values=present))
            if distinct(items):
                self._knowledge.append(UniqueSet(columns=frozenset({column})))
        if all(literal_columns) and len(columns) > 1 and all(
            any(one is None or other is None or not _may_coincide(one, other, binary) for one, other in zip(first, second, strict=True))
            for position, first in enumerate(literal_rows) for second in literal_rows[position + 1:]
        ):
            self._knowledge.append(UniqueSet(columns=frozenset(columns)))
        return ir.ValuesList(origin=origin, output_columns=columns, is_schema_complete=True, description=values.sql(dialect=self.dialect))

    def _values_column(self: IrParser, column: ir.OutputColumn, literals: list[ir.LiteralValue | None] | None) -> ir.OutputColumn:
        """`column` of a VALUES list, typed as a column declared with the type
        its literals give it (`literals`: None where a row is NULL, the whole
        list None where some row is an expression), so equality binds it as it
        binds a declared one: text by identity only where the dialect's text
        does, an integer to any other integer."""
        kind = None if literals is None else self._values_type(literals)
        if kind is None:
            return column
        return replace(column, typing=declared_typing(kind, self.dialect))

    def _values_type(self: IrParser, literals: list[ir.LiteralValue | None]) -> exp.DataType | None:
        """The type a VALUES column of these literals (None for NULL) has in
        the dialect (`DialectSemantics.values_types`), None when it is not
        certain: no literal but NULL, literals of two kinds (the engine casts
        one to the other, or raises), a boolean, an exponent, a number whose
        type the engines spell apart (`0.5`, a whole part of 0, is DECIMAL(2, 1)
        in DuckDB and MySQL, DECIMAL(1, 1) in Trino and Spark), or one beyond
        BIGINT or 18 digits either side of the point (DOUBLE, DECIMAL or
        HUGEINT, by engine)."""
        types = dict(self.semantics.values_types)
        present = [literal for literal in literals if literal is not None]
        if not present:
            return None
        if all(literal.type == "string" for literal in present):
            name = types.get("string")
        elif all(literal.type == "numeric" and _VALUES_INTEGER.fullmatch(literal.text) for literal in present):
            values = [int(literal.text) for literal in present]
            if -(2**31) in values:
                return None  # INTEGER's least value is typed apart: DuckDB 2.0.1 negates 2147483648, a BIGINT.
            if all(-(2**31) <= value < 2**31 for value in values):
                name = types.get("integer")
            elif all(-(2**63) <= value < 2**63 for value in values):
                name = types.get("bigint")
            else:
                return None
        elif all(literal.type == "numeric" and _VALUES_DECIMAL.fullmatch(literal.text) for literal in present):
            # Each literal is DECIMAL(whole + scale, scale); a column holds the widest of both.
            parts = [literal.text.removeprefix("-").split(".") for literal in present]
            whole, scale = max(len(part[0]) for part in parts), max(len(part[1]) for part in parts)
            name = f"{types['decimal']}({whole + scale}, {scale})" if "decimal" in types else None
        else:
            return None
        return None if name is None else exp.DataType.build(name, dialect=self.dialect)

    def _resolve_symbol(self: IrParser, symbol: _Symbol) -> ir.NamedRelation:
        existing = self._named_relations.get(symbol)
        if existing is not None:
            return existing

        if symbol.role is ir.RelationRole.TABLE:
            output_columns, complete = self._table_output_columns(symbol)
            named = ir.NamedRelation(
                origin=symbol.origin, output_columns=output_columns, is_schema_complete=complete, name=symbol.name, role=symbol.role
            )
            self._named_relations[symbol] = named
            self._table_knowledge(named, symbol)
            return named

        self._resolving.add(symbol)
        try:
            body = self._lower_query(symbol.body) if symbol.body is not None else None
        finally:
            self._resolving.discard(symbol)
            self._recursion_bases.pop(symbol, None)
            self._recursed.discard(symbol)
        if body is None:
            body = self._opaque_relation(symbol.body or exp.Table(this=symbol.name), symbol.required_columns)
            written = symbol.body or (symbol.statement.args.get("expression") if symbol.statement is not None else None)
            self._unsupported.append((body, _unlowered_query(written)))
        output_columns = self._aliased_outputs(body, symbol.origin, symbol.column_aliases)
        named = ir.NamedRelation(
            origin=symbol.origin,
            output_columns=output_columns,
            is_schema_complete=body.is_schema_complete,
            name=symbol.name,
            role=symbol.role,
            body=body,
        )
        self._named_relations[symbol] = named
        return named

    def _unresolved_named_relation(self: IrParser, symbol: _Symbol) -> ir.NamedRelation:
        output_columns, complete = self._table_output_columns(symbol) if symbol.role is ir.RelationRole.TABLE else (self._opaque_output_columns(symbol.required_columns, symbol.origin), False)
        named = ir.NamedRelation(
            origin=symbol.origin, output_columns=output_columns, is_schema_complete=complete, name=symbol.name, role=symbol.role
        )
        self._named_relations[symbol] = named
        if symbol.role is ir.RelationRole.TABLE:
            self._table_knowledge(named, symbol)
        return named

    def _opaque_output_columns(self: IrParser, names: Iterable[str], origin: Origin) -> tuple[ir.OutputColumn, ...]:
        if isinstance(names, Set):
            names = sorted(names, key=lambda name: (name.lower(), name))
        columns = tuple(
            ir.OutputColumn(
                origin=origin,
                name=name,
                scalar_expr=ir.OpaqueExpression(origin=origin, description=f"source column {name}"),
            )
            for name in names
        )
        self._guessed.update(columns)
        return columns

    def _recursive_relation(self: IrParser, symbol: _Symbol, source: Expr) -> ir.RecursiveRelation:
        origin = self._origin(source)
        output_columns = self._opaque_output_columns(symbol.required_columns, origin)
        if symbol in self._recursion_bases:
            self._recursed.add(symbol)
        relation = ir.RecursiveRelation(
            origin=origin,
            output_columns=output_columns,
            is_schema_complete=False,
            description=source.sql(dialect=self.dialect),
            relation_name=symbol.name,
            typed_by=self._recursion_types(symbol, source, output_columns),
        )
        self._unsupported.append((relation, "a recursive CTE or view"))
        return relation

    def _recursion_types(
        self: IrParser, symbol: _Symbol, source: Expr, output_columns: tuple[ir.OutputColumn, ...]
    ) -> tuple[ir.OutputColumn | None, ...]:
        """For each column a recursive reference reads, the base case's column
        it is typed by: the engine fixes a recursive CTE's column types from the
        base case (DuckDB casts the recursive arm to them; Postgres rejects a
        mismatch). The CTE's names are its column aliases, else the base
        case's names, matched by name; none where the base case is not known
        (the reference sits in the base case) or its columns are not all known
        (positions, and so aliases, are a guess), where the reference renames
        the columns itself, or where a name is written twice."""
        base = self._recursion_bases.get(symbol)
        if base is None or not base.is_schema_complete or _column_aliases(source):
            return (None,) * len(output_columns)
        names = [
            symbol.column_aliases[index].lower() if index < len(symbol.column_aliases) else column.name.lower()
            for index, column in enumerate(base.output_columns)
        ]
        return tuple(
            base.output_columns[names.index(column.name.lower())] if names.count(column.name.lower()) == 1 else None
            for column in output_columns
        )

    def _aliased_outputs(self: IrParser, source: ir.RelationExpr, origin: Origin, names: tuple[str, ...]) -> tuple[ir.OutputColumn, ...]:
        """The columns of a derived table over `source`, named by `names`
        (a column alias list) and then `source`'s own names, as written: a
        name may repeat (`_alias` binds only its first column)."""
        if names and not source.is_schema_complete:
            # Guessed source columns have no reliable positions.
            return self._opaque_output_columns(names, origin)
        written = [names[index] if index < len(names) else column.name for index, column in enumerate(source.output_columns)]
        return tuple(
            ir.OutputColumn(origin=origin, name=name, scalar_expr=ir.ColumnRef(origin=origin, column=column))
            for name, column in zip(written, source.output_columns)
        )

    def _alias(self: IrParser, source: ir.RelationExpr, name: str, origin: Origin, schema: str = "", column_aliases: tuple[str, ...] = ()) -> _Lowered:
        output_columns = self._aliased_outputs(source, origin, column_aliases)
        alias = ir.Alias(origin=origin, output_columns=output_columns, is_schema_complete=source.is_schema_complete, source=source, name=name)
        # A column alias list replaces names, not the repeat the source had (the engine's renames: `ir/names.py`).
        repeated = repeated_names(column.name for column in source.output_columns) | repeated_names(column.name for column in output_columns)
        # A repeated name binds its first column only; a repeat is reached by a star, never by a name.
        first: set[str] = set()
        bindings = []
        for output in output_columns:
            spelled = output.name.lower()
            bindings.append(_Binding(name.lower(), None if spelled in first else spelled, output, schema, repeated=repeated))
            first.add(spelled)
        return _Lowered(alias, tuple(bindings))

    def _opaque_relation(self: IrParser, source: Expr, names=()) -> ir.OpaqueRelation:
        origin = self._origin(source)
        return ir.OpaqueRelation(
            origin=origin,
            output_columns=self._opaque_output_columns(names, origin),
            is_schema_complete=False,
            description=source.sql(dialect=self.dialect),
        )


def _table_function_name(source: Expr, dialect: str) -> str | None:
    """The lower-case name a FROM source calls: a table function as the
    dialect writes the call, `unnest` for an UNNEST of one argument without
    ordinality. None for any other source, a qualified function (it may be the
    user's own), and an UNNEST of several arguments or a call with ordinality
    (its columns are not fixed)."""
    if isinstance(source, exp.Unnest):
        return "unnest" if len(source.expressions) == 1 and not source.args.get("offset") else None
    if isinstance(source, exp.Table) and isinstance(source.this, exp.Func) and not (source.db or source.args.get("ordinality")):
        call = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(", source.this.sql(dialect=dialect))
        return call.group(1).lower() if call else None
    return None


def _unsupported_modifier(source: Expr) -> str:
    """The FROM modifier that changes `source`'s rows, which lowers it opaque."""
    pivots = source.args.get("pivots")
    if pivots:
        return "UNPIVOT" if pivots[0].args.get("unpivot") else "PIVOT"
    if source.args.get("sample"):
        return "TABLESAMPLE"
    if source.args.get("version"):
        return "time travel (FOR SYSTEM_TIME or VERSION AS OF)"
    return "CHANGES"


def _unlowered_source(source: Expr) -> str:
    """Why a FROM source no other construct names lowers opaque."""
    if isinstance(source, exp.Values):
        return "a VALUES list without column names"
    if isinstance(source, exp.Subquery):
        return _unlowered_query(source)
    return f"a {source.key.upper()} source in FROM"


def _unsupported_source(source: Expr) -> str | None:
    """The FROM source construct that lowers opaque, if sqlassert does not support it yet."""
    if isinstance(source, exp.Lateral) or source.find(exp.Lateral) is not None:
        return "LATERAL"
    if isinstance(source, exp.Unnest) or source.find(exp.Unnest) is not None:
        return "UNNEST"
    if isinstance(source, exp.Table) and isinstance(source.this, exp.Func):
        return "a table function"
    return None


# Rows of a VALUES list past which its columns get no Enumerated Domain.
_VALUES_DOMAIN_ROWS = 100
# The integers and decimals whose VALUES column type `_values_type` is certain of.
_VALUES_INTEGER = re.compile(r"-?[0-9]{1,19}")
_VALUES_DECIMAL = re.compile(r"-?[1-9][0-9]{0,17}\.[0-9]{1,18}")
