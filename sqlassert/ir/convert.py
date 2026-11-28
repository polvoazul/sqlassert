"""Link a parsed SQL program into the framework-independent relational IR.

Declaration and scope discovery happens before lowering. This gives table,
view, and CTE references compiler-like symbol resolution: every occurrence is
a fresh Alias, while all occurrences share one memoized NamedRelation.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from functools import cache
from typing import Literal, TypeGuard, assert_never

from sqlglot import Expr, exp

from sqlassert import diagnostics as diag
from sqlassert import ir
from sqlassert.dialects import DialectSemantics, semantics
from sqlassert.ir.names import may_be_renamed, named_columns, repeated_names
from sqlassert.diagnostics import Diagnostic, quoted, quoted_all
from sqlassert.properties import (
    EnumeratedDomain, ExactlyOneJoin, ExhaustiveCase, ForeignKey, FunctionalDependency, ManyToOneJoin, NonNullColumn, NonNullColumns, NonNullElements, NonNullUniqueSet,
    OneToManyJoin, OneToOneJoin, Property, ReferentialCoverage, UniqueJoin,
    UniqueSet,
)
from sqlassert.provenance import AttachmentSite, Origin, SQL
from sqlassert.sql_parse import (
    JOIN_MARKER_NOUNS, MARKER_NOUNS, ColumnMarker, ParsedProgram, assertion_span, column_markers,
    exhaustive_span, grouping, join_marker_kind, join_origin, literal_value, marker_position,
    written_at, written_sql,
)


@dataclass(frozen=True)
class IrConversionResult:
    program: ir.Program
    knowledge: tuple[Property, ...]
    diagnostics: tuple[Diagnostic, ...] = ()
    warnings: tuple[Diagnostic, ...] = ()
    # Below: what Hazards and Rewrites read to place their findings in the
    # SQL, which the engine never needs.
    # The Join or Select written at each Attachment Site of a JOIN or Select
    # Expression; at a set operation's, the Select of its unparenthesised last
    # operand, which ends there too (none for any other last operand).
    syntax: Mapping[AttachmentSite, exp.Join | exp.Select] = field(default_factory=dict)
    # Each scalar subquery lowered as a join, with where its Select is written.
    scalar_subqueries: tuple[tuple[AttachmentSite, ir.Join], ...] = ()
    # Each Select Expression's ORDER BY keys, by its trailing site, as columns
    # of the stage it sorts: the input of a Project, else the Select's own
    # relation. Empty with no ORDER BY; None when a key is an expression or a
    # name that does not resolve to one column, and for DISTINCT ON, whose
    # ORDER BY picks the rows it keeps. A set operation's sorts its whole result.
    sort_keys: Mapping[AttachmentSite, tuple[ir.OutputColumn, ...] | None] = field(default_factory=dict)
    # Each INTERSECT and EXCEPT, sited where its keyword follows its left
    # input's last Select (no marker attaches there).
    set_operations: tuple[tuple[AttachmentSite, ir.SetOperation], ...] = ()
    # Each unparenthesised last operand of a set operation, with the site of
    # the whole query it ends (the operand has none of its own, so no marker
    # reaches it) and the operator it is the last operand of (`UNION ALL`).
    # Its select-level Hazards are reported there.
    last_operands: tuple[tuple[AttachmentSite, ir.RelationExpr, str], ...] = ()
    # Each CASE (or IF) whose results have different declared types, which
    # the engine casts to a common type, sited on its Select Expression, with
    # what it mixes (a Hazard).
    mixed_cases: tuple[tuple[AttachmentSite, str], ...] = ()


@dataclass(eq=False)
class _Symbol:
    name: str
    role: ir.RelationRole
    origin: Origin
    body: exp.Query | None = None
    statement: exp.Create | None = None
    column_aliases: tuple[str, ...] = ()
    required_columns: set[str] = field(default_factory=set)
    # Table-level constraints added after CREATE TABLE (ALTER TABLE, CREATE
    # UNIQUE INDEX), shaped like the CREATE TABLE's own, and columns set NOT NULL.
    constraints: list[Expr] = field(default_factory=list)
    not_null: set[str] = field(default_factory=set)
    # Where the SQL first reads it: an undeclared table's warning points there.
    first_line: int | None = None
    # Each unique index with an expression key part: its parts and statement.
    expression_keys: list[tuple[list[Expr], exp.Create]] = field(default_factory=list)


@dataclass(frozen=True)
class _Binding:
    qualifier: str
    # None for a repeat of a derived table's name: no reference reaches it, a star does.
    name: str | None
    column: ir.OutputColumn
    # The schema (and catalog) of an unaliased table, as `s1` in `s1.t.k`.
    schema: str = ""
    # Hidden from unqualified names: a USING column's input sides, which an
    # unqualified name reads merged (`_merge_using`).
    shadowed: bool = False
    # The lower-case names the derived table this column is of repeats
    # (`ir/names.py`): a name `<repeated>_<digits>` may be one the engine gave
    # a repeat, so no reference binds it.
    repeated: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _MarkerReference:
    """A Foreign Key marker whose referencing columns are lowered, awaiting its referenced relation."""

    marker: ColumnMarker
    kind: Literal["foreign-key", "declared-foreign-key"]
    origin: Origin
    columns: tuple[ir.OutputColumn, ...]
    target: _Symbol
    position: int


@dataclass(frozen=True)
class _ConstraintReference:
    """A `REFERENCES` constraint of a declared table onto a relation the program reaches."""

    table: _Symbol
    columns: tuple[str, ...]
    target: _Symbol
    target_columns: tuple[str, ...] | None
    origin: Origin
    # The `REFERENCES` or `FOREIGN KEY` constraint itself.
    node: Expr


@dataclass(frozen=True)
class _Lowered:
    relation: ir.RelationExpr
    bindings: tuple[_Binding, ...]


@dataclass
class IrParser:
    dialect: str
    # Unenforced keys and foreign keys become Property Declarations, as `RELY` makes them.
    trust_unenforced_keys: bool = True
    # Relations a caller binds Properties onto after conversion, by name as
    # SQL writes it, with the columns it names (the dbt plugin's relationships
    # tests): each is reached as a Foreign Key marker reaches its referenced
    # relation, so a table with no CREATE has those columns, and a fetcher
    # hydrates it.
    required_relations: tuple[tuple[str, tuple[str, ...]], ...] = ()
    _global_symbols: dict[str, _Symbol] = field(default_factory=dict)
    _symbols: list[_Symbol] = field(default_factory=list)
    _query_scopes: dict[int, dict[str, _Symbol]] = field(default_factory=dict)
    _table_symbols: dict[int, _Symbol] = field(default_factory=dict)
    _source_required: dict[int, set[str]] = field(default_factory=dict)
    _source_expressions: dict[int, Expr] = field(default_factory=dict)
    _named_relations: dict[_Symbol, ir.NamedRelation] = field(default_factory=dict)
    _resolving: set[_Symbol] = field(default_factory=set)
    # The base case of each recursive CTE or view being resolved, once lowered:
    # what a reference to it from the recursive arm takes its types from.
    _recursion_bases: dict[_Symbol, ir.RelationExpr] = field(default_factory=dict)
    # Those of them a recursive arm read: their body's set operation is recursive.
    _recursed: set[_Symbol] = field(default_factory=set)
    _knowledge: list[Property] = field(default_factory=list)
    _assertions: list[ir.Assertion] = field(default_factory=list)
    _declarations: list[Property] = field(default_factory=list)
    _diagnostics: list[Diagnostic] = field(default_factory=list)
    _warnings: list[Diagnostic] = field(default_factory=list)
    _handled_column_markers: set[int] = field(default_factory=set)
    _handled_joins: set[int] = field(default_factory=set)
    _handled_cases: set[int] = field(default_factory=set)
    _reported_cycles: set[_Symbol] = field(default_factory=set)
    _attachment_sites: list[tuple[AttachmentSite, ir.RelationExpr | ir.SimpleCase]] = field(default_factory=list)
    _syntax: dict[AttachmentSite, exp.Join | exp.Select] = field(default_factory=dict)
    # A query that is the last operand of a set operation and ends where it
    # does, by that offset, with its relation and the Select written there:
    # it has no site of its own, and the set operation takes it once lowered.
    _ending: dict[int, tuple[ir.RelationExpr, exp.Select | None]] = field(default_factory=dict)
    _sited_cases: set[int] = field(default_factory=set)
    _mixed_checked: set[int] = field(default_factory=set)
    _mixed_cases: list[tuple[AttachmentSite, str]] = field(default_factory=list)
    # Each scalar subquery lowered as a join, by id, and the qualifier of the
    # binding that holds its value.
    _scalar_values: dict[int, str] = field(default_factory=dict)
    # Each aggregate call and grouping-determined column of the grouped
    # select item being lowered, by id, and its value per group (`_lower_grouped`).
    _grouped_values: dict[int, ir.ScalarExpr] = field(default_factory=dict)
    # Each set-returning call of a select list, by id, and the qualifier of the
    # binding that holds the values it returns.
    _set_returning_values: dict[int, str] = field(default_factory=dict)
    _scalar_subqueries: list[tuple[AttachmentSite, ir.Join]] = field(default_factory=list)
    _sort_keys: dict[int, tuple[ir.OutputColumn, ...] | None] = field(default_factory=dict)
    _site_sort_keys: dict[AttachmentSite, tuple[ir.OutputColumn, ...] | None] = field(default_factory=dict)
    _set_operations: list[tuple[AttachmentSite, ir.SetOperation]] = field(default_factory=list)
    _last_operands: list[tuple[AttachmentSite, ir.RelationExpr, str]] = field(default_factory=list)
    _unsupported: list[tuple[ir.Node, str]] = field(default_factory=list)
    # Joins written inside a SELECT that lowered opaque, with its construct.
    _orphan_joins: list[tuple[ir.Join, str]] = field(default_factory=list)
    # Columns made up for names a query uses: of a table with no CREATE, or an
    # opaque relation (`_guessed`), and those a declared table does not have (`_absent`).
    _guessed: set[ir.OutputColumn] = field(default_factory=set)
    # A scalar subquery's columns, each bound to the scope that owns it.
    _scoped_columns: dict[int, ir.OutputColumn] = field(default_factory=dict)
    _absent: set[ir.OutputColumn] = field(default_factory=set)
    # Each declared table column's type, as its CREATE TABLE writes it.
    _declared_types: dict[ir.OutputColumn, exp.DataType] = field(default_factory=dict)
    # Every set operation's output column: it refers to its left input only,
    # so the left input's declared type need not describe its values.
    _set_outputs: set[ir.OutputColumn] = field(default_factory=set)
    # The comparisons already checked for a zoned timestamp's text, by id.
    _zone_checked: set[int] = field(default_factory=set)
    _untyped_calls: set[int] = field(default_factory=set)
    # Each composite column or CAST a comparison reads, by id, with the
    # comparison: a warning unless its elements are declared non-null.
    _composite_comparisons: dict[int, tuple[Origin, str, str, ir.ScalarExpr]] = field(default_factory=dict)
    _marker_targets: dict[int, _Symbol] = field(default_factory=dict)
    _marker_references: list[_MarkerReference] = field(default_factory=list)
    _constraint_references: list[_ConstraintReference] = field(default_factory=list)
    # Constraints an ALTER TABLE ... NOT VALID added: rows already there were never checked.
    _unvalidated: set[int] = field(default_factory=set)
    # The USING columns merged so far, for the qualifier of each one's binding.
    _using_columns: int = 0

    @property
    def semantics(self) -> DialectSemantics:
        return semantics(self.dialect)

    def parse(self, ast: ParsedProgram) -> IrConversionResult:
        for statement in (*ast.create_statements, ast.root_select):
            if statement is None:
                continue
            for node in statement.find_all(exp.Identifier):
                if self.dialect == "postgres" and node.quoted and node.name != node.name.lower() and node.find_ancestor(exp.Collate, exp.CollateColumnConstraint) is None:
                    diagnostic = Diagnostic(diag.UNSUPPORTED_CONSTRUCT, "case-sensitive quoted PostgreSQL identifiers are not supported", self._origin(node))
                    return IrConversionResult(ir.Program(), (), (diagnostic,))
            for collate in statement.find_all(exp.Collate, exp.CollateColumnConstraint):
                # Every COLLATE warns where it is written, whatever reads it.
                written = collate.find_ancestor(exp.ColumnDef) if isinstance(collate, exp.CollateColumnConstraint) else collate
                self._warnings.append(Diagnostic(
                    diag.UNSUPPORTED_CONSTRUCT,
                    "COLLATE is not supported by sqlassert yet: only the dialect's default collation is, so facts that "
                    "compare its values are unknown",
                    self._origin(written or collate, _source_line(written or collate)),
                ))
            for table in statement.find_all(exp.Table):
                if any("." in part.name for part in table.parts if isinstance(part, exp.Identifier)):
                    diagnostic = Diagnostic(diag.UNSUPPORTED_CONSTRUCT, "dots inside quoted relation identifiers are not supported", self._origin(table))
                    return IrConversionResult(ir.Program(), (), (diagnostic,))
        for statement in ast.create_statements:
            match statement:
                case exp.Create(kind="INDEX"):
                    self._declare_index(statement)
                case exp.Create(kind="SCHEMA"):
                    pass  # A schema states nothing about rows, like a plain index.
                case exp.Create():
                    self._declare(statement)
                case exp.Alter():
                    self._alter(statement)
                case _:
                    raise TypeError(f"Unhandled schema statement: {type(statement).__name__}")

        for symbol in tuple(self._symbols):
            if symbol.role is ir.RelationRole.VIEW and symbol.body is not None:
                self._discover_query(symbol.body, {})
        if ast.root_select is not None:
            self._discover_query(ast.root_select, {})
        for name, columns in self.required_relations:
            self._require_undeclared(self._symbol_for_name(name, {}, Origin(SQL, name)), columns)
        self._discover_constraint_references()
        self._propagate_required_columns()

        root = self._lower_query(ast.root_select) if ast.root_select is not None else None
        # Every view is a query of its own: its markers are checked whether or
        # not the root reads it, so a file of views (a project's models) needs
        # no root SELECT.
        for symbol in tuple(self._symbols):
            if symbol.role is ir.RelationRole.VIEW and symbol not in self._named_relations:
                self._resolve_symbol(symbol)
        # Referenced relations are linked last: a marker on a view may name
        # the view itself, or one that reads it.
        self._link_constraint_references()
        self._link_marker_references()
        self._report_unanalyzed(ast)

        named_relations = tuple(self._named_relations.get(symbol) or self._unresolved_named_relation(symbol) for symbol in self._symbols)
        warnings = [*self._undeclared_table_warnings(), *self._warnings, *self._composite_warnings()]
        program = ir.Program(
            named_relations=named_relations, root=root, assertions=tuple(self._assertions), declarations=tuple(self._declarations), attachment_sites=tuple(self._attachment_sites),
            unsupported=tuple(self._unsupported),
        )
        if self._orphan_joins:
            # A join inside a Named Relation first lowered under an opaque SELECT is still in the program.
            reachable = frozenset(program.nodes())
            orphans = tuple((join, construct) for join, construct in self._orphan_joins if join not in reachable)
            program = replace(program, unsupported=(*program.unsupported, *orphans))
        return IrConversionResult(
            program, tuple(self._knowledge), tuple(self._diagnostics), tuple(dict.fromkeys(warnings)),
            syntax=self._syntax, scalar_subqueries=tuple(self._scalar_subqueries), sort_keys=self._site_sort_keys,
            set_operations=tuple(self._set_operations), last_operands=tuple(self._last_operands), mixed_cases=tuple(self._mixed_cases),
        )

    def _undeclared_table_warnings(self) -> list[Diagnostic]:
        return [
            Diagnostic(
                diag.UNDECLARED_TABLE,
                f"table {symbol.name} has no CREATE TABLE in the program, so its keys, nullability and column types are unknown: "
                "declare it with CREATE TABLE, or analyze with a database connection (analyze_database)",
                replace(symbol.origin, line=symbol.first_line or symbol.origin.line),
            )
            for symbol in self._symbols
            if symbol.role is ir.RelationRole.TABLE and symbol.statement is None
        ]

    # Declaration and symbol discovery ---------------------------------------

    def _declare(self, statement: exp.Create) -> None:
        kind = (statement.kind or "").upper()
        if kind not in _SUPPORTED_CREATE_KINDS:
            self._diagnostics.append(
                Diagnostic(
                    diag.UNSUPPORTED_CREATE_STATEMENT,
                    f"create statement kind {kind or '<unknown>'} is not supported; only TABLE, VIEW, INDEX, and SCHEMA are analyzed: {statement.sql(dialect=self.dialect)}",
                )
            )
            return

        table = _created_table(statement)
        if table is None:
            return
        name = _qualified_name(table)
        key = name.lower()
        origin = Origin(SQL, statement.sql(dialect=self.dialect))
        if key in self._global_symbols:
            self._diagnostics.append(Diagnostic(diag.DUPLICATE_DECLARATION, f"relation {name} is declared more than once", origin))
            return

        role = ir.RelationRole.TABLE if kind == "TABLE" else ir.RelationRole.VIEW
        body = statement.args.get("expression")
        # The body keeps its parentheses: a LIMIT written after them is part of it.
        query = body if _unwrap_query(body) is not None else None
        aliases = tuple(column.name for column in statement.this.expressions) if role is ir.RelationRole.VIEW and isinstance(statement.this, exp.Schema) else ()
        symbol = _Symbol(name=name, role=role, origin=origin, body=query, statement=statement, column_aliases=aliases)
        self._global_symbols[key] = symbol
        self._symbols.append(symbol)

    def _declare_index(self, statement: exp.Create) -> None:
        """A unique index over plain columns is a Unique Set, like UNIQUE; one
        with an expression key part may be (`_expression_key`); a partial one,
        or any other index, states nothing about the data."""
        index = statement.this
        table = index.args.get("table") if isinstance(index, exp.Index) else None
        if not isinstance(table, exp.Table):
            self._unsupported_create(statement, "an index without a table")
            return
        symbol = self._created_before(table, statement)
        if symbol is None or not statement.args.get("unique"):
            return
        params = index.args.get("params")
        columns = params.args.get("columns") or () if isinstance(params, exp.IndexParameters) else ()
        plain = [
            column.this for column in columns
            if isinstance(column, exp.Ordered) and isinstance(column.this, exp.Column) and not column.this.table
        ]
        if not columns or params.args.get("where") is not None:
            # Uniqueness of only some rows is not a Unique Set.
            self._unsupported_create(statement, "a partial unique index")
            return
        if len(plain) != len(columns):
            parts = [column.this if isinstance(column, exp.Ordered) else column for column in columns]
            symbol.expression_keys.append(([part.unnest() for part in parts], statement))
            return
        schema = exp.Schema(expressions=[exp.to_identifier(column.name) for column in plain])
        symbol.constraints.append(exp.UniqueColumnConstraint(this=schema))

    def _alter(self, statement: exp.Alter) -> None:
        """ALTER TABLE adding PRIMARY KEY, UNIQUE, FOREIGN KEY or CHECK
        constraints, or setting columns NOT NULL. Any other action could invalidate what is
        known of the table, so a statement with one states nothing."""
        actions = statement.args.get("actions") or ()
        added: list[Expr] = []
        not_null: list[str] = []
        for action in actions:
            match action:
                case exp.AddConstraint():
                    added.extend(_unwrap_constraints(action.expressions))
                case exp.AlterColumn() if action.args.get("allow_null") is False and {
                    key for key, value in action.args.items() if value is not None and value is not False
                } == {"this"}:
                    not_null.append(action.name)
                case _:
                    added.append(action)
        if not actions or not all(_is_added_constraint(constraint) for constraint in added):
            self._diagnostics.append(Diagnostic(
                diag.UNSUPPORTED_STATEMENT,
                f"only ALTER TABLE adding PRIMARY KEY, UNIQUE, FOREIGN KEY or CHECK constraints, or setting NOT NULL, "
                f"is analyzed: {statement.sql(dialect=self.dialect)}",
                self._origin(statement),
            ))
            return
        table = statement.this
        symbol = self._created_before(table, statement) if isinstance(table, exp.Table) else None
        if symbol is None:
            return
        symbol.constraints.extend(added)
        symbol.not_null.update(not_null)
        if statement.args.get("not_valid"):
            self._unvalidated.update(id(constraint) for constraint in added)

    def _created_before(self, table: exp.Table, statement: Expr) -> _Symbol | None:
        """The table `statement` amends, which a CREATE TABLE earlier in the
        program must declare; otherwise the statement is diagnosed."""
        name = _qualified_name(table)
        symbol = self._global_symbols.get(name.lower())
        if symbol is None or symbol.role is not ir.RelationRole.TABLE or symbol.statement is None:
            self._diagnostics.append(Diagnostic(
                diag.CONSTRAINT_WITHOUT_TABLE,
                f"{name} is not a table created earlier in the program, so this statement's constraints are ignored: "
                f"{statement.sql(dialect=self.dialect)}",
                self._origin(statement),
            ))
            return None
        return symbol

    def _unsupported_create(self, statement: exp.Create, what: str) -> None:
        self._diagnostics.append(Diagnostic(
            diag.UNSUPPORTED_CREATE_STATEMENT,
            f"{what} is not analyzed: {statement.sql(dialect=self.dialect)}",
            self._origin(statement),
        ))

    def _discover_marker_targets(self, query: exp.Query, scope: dict[str, _Symbol]) -> None:
        """The relation each Foreign Key marker on `query` references."""
        for marker in column_markers(query):
            if marker.referenced_relation is not None:
                origin = Origin.marked(marker.referenced_relation, marker.span)
                target = self._symbol_for_name(marker.referenced_relation, scope, origin)
                self._marker_targets[id(marker)] = target
                self._require_undeclared(target, marker.referenced_columns)

    def _discover_query(self, query: exp.Query, inherited_scope: dict[str, _Symbol]) -> None:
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
                    origin=_placed(Origin(SQL, cte.sql(dialect=self.dialect)), cte.args.get("alias")),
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
            matched = _subquery_conjunct(conjunct)
            if matched is not None:
                self._discover_query(matched[1], scope)
        for expression in (*(_filter_conjuncts(where.this) if where is not None else ()), *query.expressions):
            for subquery in _scalar_subqueries(expression):
                if isinstance(subquery.this, exp.Select):
                    self._discover_query(subquery.this, scope)

    def _symbol_for_table(self, table: exp.Table, scope: dict[str, _Symbol]) -> _Symbol:
        symbol = self._symbol_for_name(_qualified_name(table), scope, Origin(SQL, table.sql(dialect=self.dialect)))
        if symbol.first_line is None:
            symbol.first_line = _source_line(table)
        return symbol

    def _symbol_for_name(self, name: str, scope: dict[str, _Symbol], origin: Origin) -> _Symbol:
        key = name.lower()
        if key in scope:
            return scope[key]
        symbol = self._global_symbols.get(key)
        if symbol is None:
            symbol = _Symbol(name=name, role=ir.RelationRole.TABLE, origin=origin)
            self._global_symbols[key] = symbol
            self._symbols.append(symbol)
        return symbol

    def _require_undeclared(self, symbol: _Symbol, columns: Iterable[str]) -> None:
        """Referenced columns become columns of an undeclared table only: a
        declared relation's schema is never widened by a reference to it."""
        if symbol.role is ir.RelationRole.TABLE and symbol.statement is None:
            symbol.required_columns.update(columns)

    def _discover_constraint_references(self) -> None:
        """`REFERENCES` constraints onto relations the program reaches; one onto
        a relation outside the program can never be used, so it is not linked."""
        for symbol in tuple(self._symbols):
            if symbol.role is not ir.RelationRole.TABLE or symbol.statement is None:
                continue
            for columns, table, target_columns, node in _references(symbol):
                target = self._global_symbols.get(_qualified_name(table).lower())
                if target is None or target.role is not ir.RelationRole.TABLE:
                    continue
                self._require_undeclared(target, target_columns or ())
                self._constraint_references.append(
                    _ConstraintReference(symbol, columns, target, target_columns, self._origin(node.find_ancestor(exp.ColumnDef) or node), node)
                )

    def _require(self, source: Expr, column: str) -> None:
        self._source_required.setdefault(id(source), set()).add(column)
        if _is_named_table(source) and column.lower() not in {name.lower() for name in _column_aliases(source)}:
            symbol = self._table_symbols[id(source)]
            # A declared table's columns are its CREATE's: a reference never widens them.
            if not (symbol.role is ir.RelationRole.TABLE and symbol.statement is not None):
                symbol.required_columns.add(column)

    def _propagate_required_columns(self) -> None:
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

    # Lowering ---------------------------------------------------------------

    def _lower_query(self, query: exp.Query) -> ir.RelationExpr | None:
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

    def _note_recursion_base(self, query: exp.SetOperation, base: ir.RelationExpr) -> None:
        """`query` is the body of a CTE or view being resolved: its left input,
        lowered, is the base case, which the recursive arm (lowered next) reads
        by name. A `BY NAME` set operation pairs columns by name, not position."""
        if query.args.get("by_name"):
            return
        for symbol in self._resolving:
            if _unwrap_query(symbol.body) is query:
                self._recursion_bases[symbol] = base

    def _is_recursion(self, query: exp.SetOperation) -> bool:
        """Whether `query`, lowered, is the body of a CTE or view whose
        recursive arm read it: only then does the engine type its columns from
        the base case (a body that never reads itself is an ordinary set
        operation, whose arms are cast to a common type)."""
        return any(symbol in self._recursed and _unwrap_query(symbol.body) is query for symbol in self._resolving)

    def _lower_arm(self, arm: exp.Query) -> ir.RelationExpr:
        """One input of a set operation; one that is not a SELECT or set
        operation (a VALUES list) lowers opaque, and is reported."""
        relation = self._lower_query(arm)
        if relation is None:
            relation = self._opaque_relation(arm)
            self._unsupported.append((relation, _unlowered_query(arm)))
        return relation

    def _align_by_name(
        self, query: exp.SetOperation, left: ir.RelationExpr, right: ir.RelationExpr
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

    def _lower_select(self, select: exp.Select) -> ir.RelationExpr | None:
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

    def _sampled(self, lowered: _Lowered, select: exp.Select) -> _Lowered:
        """DuckDB's `USING SAMPLE` keeps some of the rows of the FROM clause's
        output, before WHERE and grouping (probed on DuckDB 2.0.0: `WHERE g = 1
        USING SAMPLE 10 ROWS` samples the table, then filters): a row subset."""
        sample = select.args.get("sample")
        if sample is None:
            return lowered
        relation = self._row_subset(lowered.relation, sample, sample)
        remapped = dict(zip(lowered.relation.output_columns, relation.output_columns))
        return _Lowered(relation, tuple(replace(binding, column=remapped[binding.column]) for binding in lowered.bindings))

    def _name_orphan_joins(self, relation: ir.RelationExpr, start: int) -> None:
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

    def _finish_select(self, relation: ir.RelationExpr, select: exp.Select) -> ir.RelationExpr:
        relation = self._lower_limit(relation, select)
        self._register_column_markers(relation, select)
        self._add_query_site(select, relation, select, self._sort_keys.get(id(select)))
        return relation

    def _lower_limit(self, relation: ir.RelationExpr, query: exp.Query) -> ir.RelationExpr:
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

    def _lower_source(self, source: Expr) -> _Lowered:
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

    def _table_function_columns(self, source: Expr) -> tuple[str, ...] | None:
        """The columns a table function or UNNEST in FROM returns, when the
        dialect fixes them (`DialectSemantics.table_functions`); None for any
        other source and for a call whose columns are not known."""
        name = _table_function_name(source, self.dialect)
        columns = None if name is None else dict(self.semantics.table_functions).get(name)
        # An alias column list longer than the columns claimed says the call
        # returns more (an UNNEST of a map, or of an array of rows).
        return None if columns is None or len(_column_aliases(source)) > len(columns) else columns

    def _lower_table_function(self, source: Expr, columns: tuple[str, ...]) -> _Lowered:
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

    def _reads_left(self, source: Expr, left: _Lowered) -> bool:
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

    def _alias_join(self, lowered: _Lowered, source: Expr) -> _Lowered:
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

    def _lower_values(self, values: exp.Values) -> ir.ValuesList | None:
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

    def _values_column(self, column: ir.OutputColumn, literals: list[ir.LiteralValue | None] | None) -> ir.OutputColumn:
        """`column` of a VALUES list, typed as a column declared with the type
        its literals give it (`literals`: None where a row is NULL, the whole
        list None where some row is an expression), so equality binds it as it
        binds a declared one: text by identity only where the dialect's text
        does, an integer to any other integer."""
        kind = None if literals is None else self._values_type(literals)
        if kind is None:
            return column
        return replace(column, typing=self._declared_typing(kind))

    def _values_type(self, literals: list[ir.LiteralValue | None]) -> exp.DataType | None:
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

    def _resolve_symbol(self, symbol: _Symbol) -> ir.NamedRelation:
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

    def _unresolved_named_relation(self, symbol: _Symbol) -> ir.NamedRelation:
        output_columns, complete = self._table_output_columns(symbol) if symbol.role is ir.RelationRole.TABLE else (self._opaque_output_columns(symbol.required_columns, symbol.origin), False)
        named = ir.NamedRelation(
            origin=symbol.origin, output_columns=output_columns, is_schema_complete=complete, name=symbol.name, role=symbol.role
        )
        self._named_relations[symbol] = named
        if symbol.role is ir.RelationRole.TABLE:
            self._table_knowledge(named, symbol)
        return named

    def _table_output_columns(self, symbol: _Symbol) -> tuple[tuple[ir.OutputColumn, ...], bool]:
        definitions = list(symbol.statement.this.find_all(exp.ColumnDef)) if symbol.statement is not None else []
        names = [definition.name for definition in definitions]
        seen = {name.lower() for name in names}
        names.extend(column for column in sorted(symbol.required_columns, key=str.lower) if column.lower() not in seen)
        complete = symbol.statement is not None and {column.lower() for column in symbol.required_columns} <= seen
        columns = self._opaque_output_columns(names, symbol.origin)
        by_name = {definition.name: definition for definition in definitions}
        if symbol.statement is not None:
            self._absent.update(column for column in columns if column.name not in by_name)
        # A column declared with a COLLATE compares under a collation sqlassert
        # does not model (`parse` warns): it is left untyped, so its values are unknown.
        collated = {name for name, definition in by_name.items() if _collated(definition)}
        by_name = {name: definition for name, definition in by_name.items() if name not in collated}
        typed = tuple(
            replace(column, typing=self._typing_of_declaration(by_name[column.name])) if column.name in by_name else column
            for column in columns
        )
        for column in typed:
            kind = by_name[column.name].args.get("kind") if column.name in by_name else None
            if isinstance(kind, exp.DataType):
                self._declared_types[column] = kind
        return typed, complete

    def _comparison_type(self, definition: exp.ColumnDef) -> str | None:
        kind = definition.args.get("kind")
        if not isinstance(kind, exp.DataType):
            return None
        if self._unscaled_decimal(kind):
            return None
        return self._type_name(kind)

    def _type_name(self, kind: exp.DataType) -> str:
        """The name two values of one comparison type share: the type's SQL,
        without a date or time type's parameters. TIMESTAMP(3) holds values
        TIMESTAMP(6) holds unchanged, so they compare as one type (ADR 0009)."""
        if kind.this in exp.DataType.TEMPORAL_TYPES and kind.expressions:
            kind = kind.copy()
            kind.set("expressions", [])
        return kind.sql(dialect=self.dialect)

    def _casts_to(self, comparison_type: str) -> frozenset[str]:
        """The types `comparison_type` is cast to when compared with them,
        keeping different values different (`DialectSemantics.injective_casts`)."""
        return frozenset(
            self._type_name(exp.DataType.build(target, dialect=self.dialect))
            for source, target in self.semantics.injective_casts
            if self._type_name(exp.DataType.build(source, dialect=self.dialect)) == comparison_type
        )

    def _identity_comparison(self, definition: exp.ColumnDef) -> bool:
        """Declared with a type whose equal values are identical (text only
        when compared by identity)."""
        kind = definition.args.get("kind")
        if not (self._comparison_type(definition) is not None and isinstance(kind, exp.DataType)):
            return False
        if kind.this == exp.DataType.Type.TIMESTAMPTZ:
            return self.semantics.zoned_timestamp_is_instant
        if kind.this in exp.DataType.TEXT_TYPES:
            return self._is_binary_text(definition)
        return kind.this in _IDENTITY_TYPES

    def _exact_numeric(self, definition: exp.ColumnDef) -> bool:
        kind = definition.args.get("kind")
        return isinstance(kind, exp.DataType) and kind.this in _EXACT_NUMERIC_TYPES and not self._unscaled_decimal(kind)

    def _unscaled_decimal(self, kind: exp.DataType) -> bool:
        """A Postgres NUMERIC with no scale: 1.0 and 1.00 are equal values that differ."""
        return self.semantics.unscaled_decimal and kind.this == exp.DataType.Type.DECIMAL and not kind.expressions

    def _is_binary_text(self, definition: exp.ColumnDef) -> bool:
        """Declared VARCHAR or TEXT in a dialect whose default collation is
        binary: compared by identity. CHAR is not: it ignores trailing spaces
        when compared."""
        kind = definition.args.get("kind")
        return isinstance(kind, exp.DataType) and kind.this in _TEXT_TYPES and self.semantics.text_is_binary

    def _opaque_output_columns(self, names: Iterable[str], origin: Origin) -> tuple[ir.OutputColumn, ...]:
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

    def _recursive_relation(self, symbol: _Symbol, source: Expr) -> ir.RecursiveRelation:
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
        self, symbol: _Symbol, source: Expr, output_columns: tuple[ir.OutputColumn, ...]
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

    def _aliased_outputs(self, source: ir.RelationExpr, origin: Origin, names: tuple[str, ...]) -> tuple[ir.OutputColumn, ...]:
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

    def _alias(self, source: ir.RelationExpr, name: str, origin: Origin, schema: str = "", column_aliases: tuple[str, ...] = ()) -> _Lowered:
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

    def _lower_join(self, left: _Lowered, join: exp.Join) -> _Lowered:
        right = self._lower_source(join.this)
        origin = _placed(self._origin(join), join)
        kind = _join_kind(join, self.dialect)
        if kind is None:
            return self._opaque_join(left, right, join, origin)
        predicate = self._lower_join_predicate(join, left, right)
        if kind == "semi" or kind == "anti":
            # RIGHT SEMI and RIGHT ANTI keep right rows: the same join, inputs swapped.
            kept, other = (right, left) if (join.args.get("side") or "").lower() == "right" else (left, right)
            filtered = self._filtering_join(kept, other.relation, kind, predicate, origin)
            assert isinstance(filtered.relation, ir.Join)
            self._join_marker(join, filtered.relation)
            self._add_attachment_site(join, _join_label(join, self.dialect), filtered.relation)
            return filtered
        if _is_positional(join):
            # A FULL JOIN on row position: an opaque condition, as no column holds it.
            predicate = ir.OpaqueExpression(origin=origin, description="row position")
        input_columns = left.relation.output_columns + right.relation.output_columns
        output_columns = _pass_output_columns(input_columns, origin)
        remapped = {source: output for source, output in zip(input_columns, output_columns)}
        relation = ir.Join(
            origin=origin,
            output_columns=output_columns,
            is_schema_complete=left.relation.is_schema_complete and right.relation.is_schema_complete,
            kind=kind,
            left=left.relation,
            right=right.relation,
            predicate=predicate,
            # A RIGHT or FULL join cannot read its left input (DuckDB rejects it).
            lateral=kind in {"inner", "left", "cross"} and self._reads_left(join.this, left),
        )
        bindings = tuple(
            replace(binding, column=remapped[binding.column])
            for binding in left.bindings + right.bindings
        )
        self._join_marker(join, relation)
        self._add_attachment_site(join, _join_label(join, self.dialect), relation)
        lowered = _Lowered(relation, bindings)
        return self._merge_using(lowered, join, kind, len(left.bindings), origin) if join.args.get("using") else lowered

    def _merge_using(self, lowered: _Lowered, join: exp.Join, kind: ir.JoinKind, left_count: int, origin: Origin) -> _Lowered:
        """`JOIN ... USING (k)` outputs one `k`: the left input's for an INNER
        or LEFT JOIN (equal to the right's wherever both exist), the right's
        for a RIGHT JOIN, and `coalesce(left.k, right.k)` for a FULL JOIN,
        where either side may be padded. An unqualified `k` reads it, so a
        later `USING (k)` or `WHERE k = ...` sees one column; `a.k` and `b.k`
        still read their own side.

        The bindings are in the order a star over the join selects them (the
        shadowed ones, which a star skips, stay for `a.k` and `a.*`): the
        merged columns first in USING order, then the left input's columns,
        then the right's (standard SQL); or each at its left column's place, or
        first in the left input's order, where the dialect does so
        (`using_star_order`). A
        USING name that is not one column of each input leaves the join's
        columns unknown, as the engine's are then not these."""
        bindings = list(lowered.bindings)
        merging: list[tuple[int, str, int]] = []
        unmerged = False
        for identifier in join.args.get("using") or ():
            name = identifier.name.lower()
            sides = [
                [index for index in (range(left_count) if left else range(left_count, len(bindings)))
                 if bindings[index].name == name and not bindings[index].shadowed and not bindings[index].qualifier.startswith(_SCALAR_QUALIFIER)
                 and not may_be_renamed(bindings[index].repeated, name)]
                for left in (True, False)
            ]
            if any(len(side) != 1 for side in sides):
                unmerged = True
                continue
            (mine,), (theirs,) = sides
            for index in (mine, theirs):
                bindings[index] = replace(bindings[index], shadowed=True)
            merging.append((mine, name, theirs))
        relation = lowered.relation
        values: tuple[ir.OutputColumn, ...] = ()
        if (kind == "full" and merging) or (unmerged and relation.is_schema_complete):
            passed = _pass_output_columns(relation.output_columns, origin)
            remapped = dict(zip(relation.output_columns, passed))
            bindings = [replace(binding, column=remapped[binding.column]) for binding in bindings]
            if kind == "full":
                values = tuple(
                    ir.OutputColumn(origin=origin, name=name, scalar_expr=ir.Coalesce(origin=origin, arguments=(
                        ir.ColumnRef(origin=origin, column=bindings[mine].column), ir.ColumnRef(origin=origin, column=bindings[theirs].column),
                    )))
                    for mine, name, theirs in merging
                )
            relation = ir.Project(
                origin=origin, output_columns=(*passed, *values), is_schema_complete=relation.is_schema_complete and not unmerged, input=relation,
            )
        merged: list[tuple[int, _Binding]] = []
        for position, (mine, name, theirs) in enumerate(merging):
            column = values[position] if kind == "full" else bindings[theirs if kind == "right" else mine].column
            self._using_columns += 1
            merged.append((mine, _Binding(f"{_USING_QUALIFIER}{self._using_columns}", name, column)))
        order = self.semantics.using_star_order
        if order == "left_position":
            at = dict(merged)
            ordered = []
            for index, binding in enumerate(bindings):
                ordered.extend((at[index], binding) if index in at else (binding,))
        else:
            ordered = [*(binding for _, binding in (sorted(merged, key=lambda item: item[0]) if order == "left_order" else merged)), *bindings]
        return _Lowered(relation, tuple(ordered))

    def _opaque_join(self, left: _Lowered, right: _Lowered, join: exp.Join, origin: Origin) -> _Lowered:
        """A join whose kind is not modelled: every column it outputs is opaque,
        and a marker on it is reported as unanalyzed."""
        description = join.sql(dialect=self.dialect)
        input_columns = left.relation.output_columns + right.relation.output_columns
        opaque = {
            column: ir.OutputColumn(origin=origin, name=column.name, scalar_expr=ir.OpaqueExpression(origin=origin, description=description))
            for column in input_columns
        }
        relation = ir.OpaqueRelation(origin=origin, output_columns=tuple(opaque.values()), is_schema_complete=False, description=description)
        keywords = " ".join(part for part in (join.args.get("method"), join.side, join.kind, "JOIN") if part)
        self._unsupported.append((relation, keywords + (" in ClickHouse" if self.dialect == "clickhouse" else "")))
        return _Lowered(relation, tuple(
            replace(binding, column=opaque[binding.column]) for binding in left.bindings + right.bindings
        ))

    def _join_marker(self, join: exp.Join, relation: ir.Join) -> None:
        kind = join_marker_kind(join)
        if kind is not None:
            self._handled_joins.add(id(join))
        cardinality = {"unique-join": UniqueJoin, "many-to-one-join": ManyToOneJoin, "one-to-many-join": OneToManyJoin, "one-to-one-join": OneToOneJoin}
        if kind in cardinality and relation.kind in {"semi", "anti"}:
            # It keeps or drops left rows whole and outputs no right row: cardinality does not apply.
            self._diagnostics.append(Diagnostic(
                diag.CARDINALITY_ON_FILTERING_JOIN,
                f"the {JOIN_MARKER_NOUNS[kind]} marker on line {join_origin(join, self.dialect).line} is on a {relation.kind} join, "
                "which outputs no right rows: join cardinality does not apply to it",
                join_origin(join, self.dialect),
            ))
            return
        match kind:
            case "unique-join" | "many-to-one-join" | "one-to-many-join" | "one-to-one-join":
                self._assertions.append(ir.Assertion(origin=join_origin(join, self.dialect), property=cardinality[kind](join=relation)))
            case "exactly-one-join":
                self._assertions.append(
                    ir.Assertion(origin=join_origin(join, self.dialect), property=ExactlyOneJoin(join=relation))
                )
            case None:
                pass
            case _:
                assert_never(kind)

    def _lower_join_predicate(self, join: exp.Join, left: _Lowered, right: _Lowered) -> ir.ScalarExpr | None:
        """The ON condition; USING is an AND of one equality per column."""
        using = join.args.get("using")
        if using:
            return _and(tuple(
                ir.Equality(
                    origin=self._origin(identifier, _source_line(identifier)),
                    left=self._lower_expression(
                        exp.column(identifier.name), left.bindings, schema_complete=left.relation.is_schema_complete, line=_source_line(identifier),
                    ),
                    right=self._lower_expression(
                        exp.column(identifier.name), right.bindings, schema_complete=right.relation.is_schema_complete, line=_source_line(identifier),
                    ),
                )
                for identifier in using
            ), self._origin(join))
        predicate = join.args.get("on")
        if predicate is None:
            return None
        complete = left.relation.is_schema_complete and right.relation.is_schema_complete
        return self._lower_condition(predicate, _filter_conjuncts(predicate), left.bindings + right.bindings, schema_complete=complete)

    def _lower_condition(
        self, source: Expr, conjuncts: list[Expr], bindings: tuple[_Binding, ...], *, schema_complete: bool
    ) -> ir.ScalarExpr:
        """The AND of `conjuncts`, the top-level conjuncts of `source`."""
        assert conjuncts, "a condition has at least one conjunct"
        lowered = _and(
            tuple(self._lower_conjunct(conjunct, bindings, schema_complete=schema_complete) for conjunct in conjuncts),
            self._origin(source, _source_line(source)),
        )
        assert lowered is not None
        return lowered

    def _lower_conjunct(self, conjunct: Expr, bindings: tuple[_Binding, ...], *, schema_complete: bool) -> ir.ScalarExpr:
        return self._lower_expression(conjunct, bindings, schema_complete=schema_complete, line=_source_line(conjunct))

    def _expand_stars(self, items: list[Expr], lowered: _Lowered, *, grouped: bool) -> tuple[list[Expr], str | None] | None:
        """`items` with each star (`*`, `t.*`, with DuckDB's EXCLUDE, REPLACE
        and RENAME) as the columns it selects, when every input column is
        known (`_star_expansion`); and why a star stayed one item although
        they are, which the caller reports. Each star expands on its own: one
        that cannot is an opaque item beside the others' columns. Not a
        modified one: its modifiers cannot be honoured, so which names the
        select outputs (an excluded or renamed column is no longer, or now, a
        name another item may repeat) is unknown, and the select is opaque
        (None). A star in a GROUP BY select is left as it is."""
        stars = [star for item in items if (star := _projection_star(item)) is not None]
        if any(any(star.args.values()) for star in stars) and (self.dialect != "duckdb" or grouped or not lowered.relation.is_schema_complete):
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
            columns = None if star is None else _star_expansion(item, star, lowered)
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

    def _lower_select_tail(self, lowered: _Lowered, select: exp.Select) -> ir.RelationExpr:
        if select.args.get("laterals"):
            # Hive and Spark's LATERAL VIEW repeats each row per generated value.
            opaque = self._opaque_relation(select, _selected_output_names(select))
            self._unsupported.append((opaque, "LATERAL VIEW"))
            return opaque
        keys = grouping(select)
        items = select.expressions
        unexpanded = None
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
        self, select: exp.Select, projections: list[Expr], bindings: tuple[_Binding, ...], relation: ir.RelationExpr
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

    def _fan_out(self, lowered: _Lowered, calls: list[Expr], origin: Origin) -> _Lowered:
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

    def _filter(self, lowered: _Lowered, where: exp.Where) -> _Lowered:
        """WHERE: each `EXISTS`, `NOT EXISTS`, or `IN (subquery)` conjunct as a
        semi or anti join (Paulley §4.4.2), the other conjuncts as one Filter."""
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

    def _correlated(self, select: exp.Select, inner: _Lowered, outer: _Lowered) -> bool | None:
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
        self, column: exp.Column, inner: _Lowered, outer: _Lowered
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

    def _owns(self, binding: _Binding) -> Literal["yes", "no", "unknown"]:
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
        self, lowered: _Lowered, expressions: Sequence[Expr]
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
        self, lowered: _Lowered, subquery: exp.Subquery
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
        self, lowered: _Lowered, subquery: exp.Subquery, select: exp.Select, right: _Lowered,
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

    def _subquery_join(self, lowered: _Lowered, conjunct: Expr) -> _Lowered | None:
        """`EXISTS (SELECT ... FROM r WHERE p)` as a semi join of r on p, and
        `NOT EXISTS` as an anti join; `p` may read the outer row (a dependent
        join, so the IR stays a DAG). `x IN (SELECT a ...)` as a semi join on
        `x = a`. Not `NOT IN`: a NULL among the values makes it reject every row."""
        matched = _subquery_conjunct(conjunct)
        if matched is None:
            return None
        kind, select, operand = matched
        if operand is None:
            source = _from_source(select)
            if source is None or grouping(select) is not None or any(
                select.args.get(key) for key in ("having", "qualify", "distinct", "limit", "offset", "with", "windows")
            ) or any(join.args.get("method") == "NATURAL" for join in _all_joins(select)):
                # Grouped by nothing (`grouping` is []), it returns one row whatever its WHERE: EXISTS is always true.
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
            if subquery is None or len(subquery.output_columns) != 1:
                return None
            relation = subquery
            predicate = ir.Equality(
                origin=self._origin(conjunct, _source_line(conjunct)),
                left=self._lower_expression(operand, lowered.bindings, schema_complete=lowered.relation.is_schema_complete),
                right=ir.ColumnRef(origin=subquery.origin, column=subquery.output_columns[0]),
            )
        return self._filtering_join(lowered, relation, kind, predicate, self._origin(conjunct))

    def _filtering_join(
        self, left: _Lowered, right: ir.RelationExpr, kind: ir.JoinKind, predicate: ir.ScalarExpr | None, origin: Origin
    ) -> _Lowered:
        """A semi or anti join: it keeps or drops left rows, and outputs only theirs."""
        output_columns = _pass_output_columns(left.relation.output_columns, origin)
        remapped = {source: output for source, output in zip(left.relation.output_columns, output_columns)}
        relation = ir.Join(
            origin=origin, output_columns=output_columns, is_schema_complete=left.relation.is_schema_complete,
            kind=kind, left=left.relation, right=right, predicate=predicate,
        )
        return _Lowered(relation, tuple(replace(binding, column=remapped[binding.column]) for binding in left.bindings))

    def _project(self, lowered: _Lowered, items: list[Expr], origin: Origin) -> ir.Project:
        output_columns = self._selected_output_columns(items, lowered)
        return ir.Project(origin=origin, output_columns=output_columns, is_schema_complete=True, input=lowered.relation)

    def _lower_aggregate(self, lowered: _Lowered, select: exp.Select, keys: list[Expr]) -> ir.RelationExpr | None:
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

    def _lower_having(self, aggregate: ir.Aggregate, items: list[Expr], having: exp.Having) -> ir.Filter:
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

    def _computed_over_aggregates(self, expression: Expr) -> bool:
        """Whether a grouped select item computes a value from aggregate
        calls, rather than being one: `max(sal) + 1`, not `max(sal)`. One
        with a window or a subquery stays an Aggregate output."""
        return (
            not _is_aggregate_call(expression) and bool(_outermost_aggregate_calls(expression))
            and expression.find(exp.Window, exp.Query, exp.Subquery) is None
        )

    def _repeatable(self, expression: Expr) -> bool:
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

    def _lower_distinct(self, lowered: _Lowered, select: exp.Select, items: list[Expr]) -> ir.Distinct | None:
        distinct = select.args.get("distinct")
        if distinct is None or select.args.get("having") is not None or _only_star(items):
            return None
        if select.args.get("where") is not None:
            lowered = self._filter(lowered, select.args["where"])
        return ir.Distinct(
            origin=self._placed(select), output_columns=self._selected_output_columns(items, lowered),
            is_schema_complete=True, input=lowered.relation,
        )

    def _lower_qualify(
        self, lowered: _Lowered, select: exp.Select, items: list[Expr], qualify: exp.Qualify,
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
        self, relation: ir.RelationExpr | None, select: exp.Select, items: list[Expr], *, grouped: bool,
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

    def _note_constant_partition(self, relation: ir.RelationExpr, qualify: exp.Qualify, select: exp.Select) -> None:
        """Records `relation`, the select after its QUALIFY, as not modelled
        when a window of the QUALIFY partitions by a constant: its one
        partition is read as an unknown row subset (`_partition_plan`)."""
        if _constant_partition_keys(qualify, select):
            self._unsupported.append((relation, _CONSTANT_PARTITION))

    def _row_subset(self, relation: ir.RelationExpr, clause: Expr, dropping: Expr) -> ir.Filter:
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
        self, lowered: _Lowered, select: exp.Select, items: list[Expr], on: Expr,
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
        self, lowered: _Lowered, select: exp.Select, items: list[Expr], partitions: Sequence[Expr] | None,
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

    def _partition_plan(self, partitions: Sequence[Expr], items: list[Expr], *, grouped: bool = False) -> list[int | Expr] | None:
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

    def _selected_output_columns(self, items: list[Expr], lowered: _Lowered) -> tuple[ir.OutputColumn, ...]:
        columns = []
        for item in items:
            expression = item.this if isinstance(item, exp.Alias) else item
            value = self._lower_expression(expression, lowered.bindings, schema_complete=lowered.relation.is_schema_complete)
            columns.append(self._output_column(item, expression, value))
        self._state_row_numbers(items, columns)
        return tuple(columns)

    def _state_row_numbers(self, items: list[Expr], columns: list[ir.OutputColumn]) -> None:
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
        if any(_set_returning_calls(item, self.dialect) for item in items):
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

    def _output_column(self, item: Expr, expression: Expr, value: ir.ScalarExpr) -> ir.OutputColumn:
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
                kind = self._result_type(expression)
        if kind is not None:
            self._declared_types[column] = kind
        return column

    def _declared_typing(self, kind: exp.DataType) -> ir.ValueTyping | None:
        """How a column declared with `kind` compares; None when it has no comparison type."""
        return self._typing_of_declaration(exp.ColumnDef(kind=kind))

    def _typing_of_declaration(self, definition: exp.ColumnDef) -> ir.ValueTyping | None:
        comparison_type = self._comparison_type(definition)
        if comparison_type is None:
            return None
        kind = definition.args["kind"]
        return ir.ValueTyping(
            comparison_type, self._is_binary_text(definition), self._identity_comparison(definition), self._exact_numeric(definition),
            floating=kind.this in _FLOATS, integer=_INTEGER_RANK.get(kind.this),
            text=kind.this in exp.DataType.TEXT_TYPES, temporal=kind.this in exp.DataType.TEMPORAL_TYPES,
            casts_to=self._casts_to(comparison_type),
        )

    def _cast_typing(self, cast: exp.Cast) -> ir.ValueTyping | None:
        """A CAST (TRY_CAST too: a failure is NULL, which equals nothing) has the
        type it names, text included: text compares under the engine's default
        collation (docs/dialects.md), whatever the operand was."""
        return self._declared_typing(cast.to)

    def _fixed_typing(self, expression: Expr) -> ir.ValueTyping | None:
        """The type of a call whose result type the dialect fixes (`_result_type`)."""
        kind = self._result_type(expression)
        return None if kind is None else self._declared_typing(kind)

    def _literal_typing(self, literal: ir.LiteralValue | None) -> ir.ValueTyping | None:
        """How a literal compares, from the type the dialect gives one of its kind.

        A string is text (by identity where the dialect's is); a boolean a
        BOOLEAN; an integer an INT where it fits, else a BIGINT, and a decimal
        beyond BIGINT or written with a point, or an exponent, the type
        `DialectSemantics.literal_types` names for it (a float is
        `floating`), or none where the dialect's is not claimed. A number
        of more than 38 digits is none: DuckDB turns it into a DOUBLE."""
        if literal is None:
            return None
        match literal.type:
            case "string":
                return self._declared_typing(exp.DataType.build("TEXT", dialect=self.dialect))
            case "boolean":
                return self._declared_typing(exp.DataType.build("BOOLEAN", dialect=self.dialect))
            case "numeric":
                pass
            case _:
                assert_never(literal.type)
        text = literal.text
        if re.fullmatch(r"-?[0-9]+", text):
            if -(2**31) <= int(text) < 2**31:
                return self._declared_typing(exp.DataType.build("INT", dialect=self.dialect))
            if -(2**63) <= int(text) < 2**63:
                return self._declared_typing(exp.DataType.build("BIGINT", dialect=self.dialect))
            kind = "decimal"
        else:
            kind = "exponent" if "e" in text.lower() else "decimal"
        if sum(character.isdigit() for character in text.split("e")[0].split("E")[0]) > _EXACT_LITERAL_DIGITS:
            return None
        name = dict(self.semantics.literal_types).get(kind)
        if name is None:
            return None
        declared = exp.DataType.build(name, dialect=self.dialect)
        if declared.this in _FLOATS:
            return self._declared_typing(declared)
        # An exact number is compared by value. A literal is one value, so its
        # scale (PostgreSQL's NUMERIC keeps the one written) does not matter.
        return ir.ValueTyping("DECIMAL LITERAL", False, True, True)

    def _constant(self, origin: Origin, value: ir.LiteralValue | None) -> ir.Constant:
        return ir.Constant(origin=origin, value=value, typing=self._literal_typing(value))

    def _result_type(self, expression: Expr) -> exp.DataType | None:
        """The type the dialect returns for `expression`, a call of a function
        whose result type does not depend on its arguments' (`DialectSemantics.result_types`)."""
        name = dict(self.semantics.result_types).get(_function_key(expression))
        return exp.DataType.build(name, dialect=self.dialect) if name is not None else None

    def _argument_typing(self, expression: Expr, arguments: Sequence[Expr]) -> ir.ArgumentTyping | None:
        """How the type of `expression` follows one of its `arguments` (the
        SQLGlot nodes lowered, in order), where the dialect says it does
        (`DialectSemantics.argument_result_types`)."""
        key = _function_key(expression)
        for node, argument, mapping in self.semantics.argument_result_types:
            value = expression.args.get(argument)
            if node != key or not isinstance(value, Expr):
                continue
            position = next((index for index, candidate in enumerate(arguments) if candidate is value), None)
            if position is None:
                return None
            results = []
            for argument_type, result_type in mapping:
                if argument_type == "*":
                    continue
                typing = self._declared_typing(exp.DataType.build(result_type, dialect=self.dialect))
                if typing is not None:
                    results.append((exp.DataType.build(argument_type, dialect=self.dialect).sql(dialect=self.dialect), typing))
            return ir.ArgumentTyping(position, tuple(results), keeps=("*", "=") in mapping)
        return None

    def _aggregate_output_columns(self, items: list[Expr], source: _Lowered, grouped_items: set[int]) -> tuple[ir.OutputColumn, ...]:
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
        self, expression: Expr, source: _Lowered, determined: Callable[[ir.OutputColumn], bool], *, empty: bool,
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

    def _aggregate_value(self, call: Expr, source: _Lowered, *, empty: bool) -> ir.ScalarExpr | None:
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

    def _grouping_determined(self, grouping: set[ir.OutputColumn], relation: ir.RelationExpr) -> Callable[[ir.OutputColumn], bool]:
        """Whether its `grouping` columns determine a column of `relation`: one of those,
        and every column of a table occurrence whose primary key, declared in
        the SQL, they include (SQL's functional dependence on a key, which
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
            key = None if symbol is None or symbol.role is not ir.RelationRole.TABLE or symbol.statement is None else _primary_key(symbol)
            if key and {name.lower() for name in key} <= names:
                keyed.add(alias)
        return lambda column: column in grouping or occurrence(column)[0] in keyed

    def _reads_renamed(self, column: exp.Column, bindings: Iterable[_Binding], qualifier: str, schema: str, origin: Origin) -> bool:
        """Whether `column` may name a column the engine renamed, one of a
        derived table that repeats a name (`_renamed`): it then binds nothing,
        and warns, since which column it is depends on the engine. A name the
        derived table repeats binds its first column, best effort (ADR 0008),
        and warns too."""
        if column.meta.get("star"):
            return False  # A star's expansion carries each column itself.
        bindings = tuple(bindings)
        name = column.name.lower()
        at = origin if origin.line is not None else replace(origin, line=_source_line(column))
        found = _renamed(bindings, qualifier, schema, name)
        if found is None:
            first = next((
                binding for binding in bindings
                if binding.name == name and name in binding.repeated and not binding.shadowed
                and (not qualifier or (binding.qualifier == qualifier and (not schema or binding.schema == schema)))
            ), None)
            if first is not None:
                self._warnings.append(Diagnostic(
                    diag.AMBIGUOUS_DUPLICATE_COLUMN,
                    f"column {quoted(column.name)} is ambiguous: {first.qualifier} outputs the name {quoted(column.name)} more than once, "
                    "and sqlassert reads the first, as DuckDB does (another engine rejects the reference): "
                    "give the repeated columns distinct aliases",
                    at,
                ))
            return False
        table, repeated = found
        self._warnings.append(Diagnostic(
            diag.AMBIGUOUS_DUPLICATE_COLUMN,
            f"column {quoted(column.name)} may be one the engine renamed: {table} outputs the name {quoted(repeated)} more than once, "
            f"and DuckDB names the repeats {quoted(repeated + '_1')}, {quoted(repeated + '_2')}, ... (another engine rejects them or names them otherwise), "
            "so which column it reads depends on the engine: give the repeated columns distinct aliases",
            at,
        ))
        return True

    def _lower_expression(
        self, expression: Expr, bindings: tuple[_Binding, ...], *, schema_complete: bool = False, line: int | None = None
    ) -> ir.ScalarExpr:
        """An unqualified column resolves by name across several sources only
        when every source's schema is complete: otherwise the one visible match
        might be shadowed by a column of a source whose columns are unknown.

        A Builtin becomes a Call; any other function or operator an
        OpaquePureFunction of its lowered arguments, unless its value is not a
        function of them (`_NOT_A_FUNCTION_OF_ITS_COLUMNS`)."""
        origin = self._origin(expression, line)
        if (grouped := self._grouped_values.get(id(expression))) is not None:
            return grouped

        def lower(node: Expr) -> ir.ScalarExpr:
            return self._lower_expression(node, bindings, schema_complete=schema_complete)

        if isinstance(expression, exp.Case | exp.If) and id(expression) not in self._mixed_checked:
            self._mixed_checked.add(id(expression))
            self._mixed_results(expression, lower)
        if isinstance(expression, exp.Subquery) and id(expression) in self._scalar_values:
            qualifier = self._scalar_values[id(expression)]
            value = next((binding.column for binding in bindings if binding.qualifier == qualifier), None)
            if value is not None:
                return ir.ColumnRef(origin=origin, column=value)
        if id(expression) in self._set_returning_values:
            qualifier = self._set_returning_values[id(expression)]
            value = next((binding.column for binding in bindings if binding.qualifier == qualifier), None)
            if value is not None:
                return ir.ColumnRef(origin=origin, column=value)
        if isinstance(expression, exp.Column) and id(expression) in self._scoped_columns:
            column = self._scoped_columns[id(expression)]
            if any(binding.column is column for binding in bindings):
                return ir.ColumnRef(origin=origin, column=column)
        if isinstance(expression, exp.Column) and isinstance(carried := expression.meta.get("star"), _Carried):
            if any(binding.column is carried.column for binding in bindings):
                return ir.ColumnRef(origin=origin, column=carried.column)
        if isinstance(expression, exp.Column):
            if expression.table:
                schema = _schema_path(expression)
                matches = [
                    binding for binding in bindings
                    if binding.qualifier == expression.table.lower() and binding.name == expression.name.lower() and (not schema or binding.schema == schema)
                ]
                if self._reads_renamed(expression, bindings, expression.table.lower(), schema, origin):
                    matches = []
            elif schema_complete or len({
                binding.qualifier for binding in bindings if not binding.qualifier.startswith((_SCALAR_QUALIFIER, _USING_QUALIFIER))
            }) == 1:
                matches = [binding for binding in bindings if binding.name == expression.name.lower() and not binding.shadowed]
                if self._reads_renamed(expression, bindings, "", "", origin):
                    matches = []
            else:
                matches = []
                sources = ", ".join(dict.fromkeys(binding.qualifier for binding in bindings))
                self._warnings.append(Diagnostic(
                    diag.AMBIGUOUS_COLUMN,
                    f"column {quoted(expression.name)} is unqualified and more than one source may own it ({sources}), "
                    "since some have no declared columns: qualify it, declare those tables with CREATE TABLE, "
                    "or analyze with a database connection (analyze_database)",
                    origin if origin.line is not None else replace(origin, line=_source_line(expression)),
                ))
            if len(matches) == 1:
                return ir.ColumnRef(origin=origin, column=matches[0].column)
            return ir.OpaqueExpression(origin=origin, description=expression.sql(dialect=self.dialect))
        if isinstance(expression, _COMPARISONS):
            self._check_zoned_text(expression, lower, self._origin(expression, line or _source_line(expression)))
        description = expression.sql(dialect=self.dialect)
        quantified = isinstance(expression, exp.Binary) and any(
            isinstance(operand, (exp.Any, exp.All)) for operand in (expression.this, expression.expression)
        )  # `n > ANY (...)` is FALSE over no rows, even for a NULL `n`.
        match expression:
            case exp.Paren():
                return self._lower_expression(expression.this, bindings, schema_complete=schema_complete, line=line)
            case exp.Collate():
                return ir.OpaqueExpression(origin=origin, description=description)  # `parse` warns.
            case exp.Null():
                return ir.NullLiteral(origin=origin)
            case exp.Count():
                return ir.Count(origin=origin, description=description)
            case exp.Coalesce():
                return ir.Coalesce(origin=origin, arguments=tuple(lower(argument) for argument in (expression.this, *expression.expressions)))
            case exp.Case() if expression.this is not None:
                return self._lower_case(expression, bindings, schema_complete=schema_complete)
            case exp.And():
                return self._lower_condition(expression, _conjuncts(expression), bindings, schema_complete=schema_complete)
            case exp.Or():
                return ir.Or(origin=origin, parts=tuple(
                    self._lower_condition(branch, _conjuncts(branch), bindings, schema_complete=schema_complete)
                    for branch in _disjuncts(expression)
                ))
            case exp.EQ() if not quantified:
                return ir.Equality(
                    origin=origin, left=lower(expression.this), right=lower(expression.expression),
                    total=self._checked_comparison(expression, lower),
                )
            case exp.NullSafeEQ() if not quantified:
                return ir.NullSafeEquality(
                    origin=origin, left=lower(expression.this), right=lower(expression.expression),
                    rejects=self._checked_comparison(expression, lower),
                )
            case exp.NullSafeNEQ() if not quantified:
                return ir.Call(origin=origin, function=_IS_DISTINCT_FROM, arguments=(lower(expression.this), lower(expression.expression)), description=description)
            case exp.EQ() | exp.NEQ() | exp.GT() | exp.GTE() | exp.LT() | exp.LTE() if isinstance(expression.expression, exp.Any) and not isinstance(expression.this, (exp.Any, exp.All)):
                function = _any_comparison(type(expression))
                arguments = (lower(expression.this), lower(expression.expression))
                return ir.Call(origin=origin, function=function, arguments=arguments, description=description)
            case exp.Exists():
                subquery = ir.OpaqueExpression(origin=origin, description=description)
                return ir.Call(origin=origin, function=_EXISTS, arguments=(subquery,), description=description)
            case exp.Is(expression=exp.Null()):
                return ir.IsNull(origin=origin, operand=lower(expression.this))
            case exp.Is(expression=exp.Boolean() as truth):
                function = _IS_TRUE if truth.this else _IS_FALSE
                return ir.Call(origin=origin, function=function, arguments=(lower(expression.this),), description=description)
            case exp.Not(this=exp.Is(expression=exp.Null()) as test):
                return ir.IsNotNull(origin=origin, operand=lower(test.this))
            case exp.In() if expression.expressions and not any(expression.args.get(key) for key in ("query", "unnest", "field")):
                return ir.InList(origin=origin, operand=lower(expression.this), values=tuple(lower(value) for value in expression.expressions))
            case _:
                pass
        value = literal_value(expression) or _cast_integer_literal(expression)
        if value == ir.LiteralValue(type="string", text="") and self.semantics.empty_string_is_null:
            return ir.NullLiteral(origin=origin)
        if value is not None or isinstance(expression, exp.Literal):
            return self._constant(origin, value)
        builtin = dialect_builtins(self.semantics).get(type(expression))
        if builtin is not None and not quantified:
            function, keys = builtin
            if type(expression) is exp.Cast and function.total is not None and self._is_json(expression.this, lower):
                # `CAST(JSON 'null' AS BIGINT)` is NULL.
                function = replace(function, total=None)
            values = [value for key in keys for value in _as_list(expression.args[key])]
            # `trim(x, chars)` and `floor(x, 2)` read more than their Builtin's arguments.
            extra = type(expression) in _ONE_ARGUMENT_BUILTINS and any(
                value for key, value in expression.args.items() if key not in keys
            )
            if function.accepts(len(values)) and not extra:
                arguments = tuple(lower(value) for value in values)
                if (
                    type(expression) is exp.Like and self.semantics.text_is_binary
                    and isinstance(arguments[1], ir.Constant)
                    and (pattern := arguments[1].value) is not None and pattern.type == "string"
                    and not any(character in pattern.text for character in "%_\\")
                    and expression.find_ancestor(exp.Escape) is None
                    and (kind := self._declared_type(arguments[0], through_sets=False)) is not None
                    and kind.this in _TEXT_TYPES
                ):
                    return ir.Equality(origin=origin, left=arguments[0], right=arguments[1], total=True)
                composites = [
                    (value, argument) for value, argument in zip(values, arguments)
                    if function.name in _ORDER_COMPARISONS and function.total is not None and self._is_composite(value, lower)
                ]
                if composites:
                    function, arguments = self._composite_comparison(expression, function, arguments, composites, self._origin(expression, line or _source_line(expression)))
                call = ir.Call(origin=origin, function=function, arguments=arguments, description=description)
                if type(expression) is exp.Cast:
                    return replace(call, typing=self._cast_typing(expression))
                return self._typed_call(expression, replace(call, typing=self._fixed_typing(expression), typed_by=self._argument_typing(expression, values)))
        if isinstance(expression, _NOT_A_FUNCTION_OF_ITS_COLUMNS):
            # A function SQLGlot does not know has the type the dialect gives it, if any.
            opaque = ir.OpaqueExpression(origin=origin, description=description, typing=self._fixed_typing(expression) if isinstance(expression, exp.Anonymous) else None)
            if isinstance(expression, exp.Anonymous):
                self._typed_call(expression, opaque)
            if isinstance(expression, exp.Window):
                if _row_number_window(expression) is not None:
                    # An integer type in every engine, whichever (docs/dialects.md).
                    opaque = replace(opaque, typing=self._declared_typing(exp.DataType.build("BIGINT", dialect=self.dialect)))
                self._unsupported.append((opaque, "a window function (other than a row_number() select item or QUALIFY row_number() ... = 1)"))
            return opaque
        if isinstance(expression, exp.Case) or isinstance(expression, exp.If):
            # A searched CASE (a simple one is a SimpleCase) or IF: conditions and results, flat.
            parts = _selection_parts(expression)
            return ir.OpaquePureFunction(
                origin=origin, arguments=tuple(lower(part) for part, _ in parts), description=description,
                results=tuple(index for index, (_, is_result) in enumerate(parts) if is_result),
            )
        children = list(expression.iter_expressions())
        opaque_call = ir.OpaquePureFunction(origin=origin, arguments=tuple(lower(child) for child in children), description=description)
        if isinstance(expression, exp.Cast):
            return replace(opaque_call, typing=self._cast_typing(expression))  # TRY_CAST.
        return self._typed_call(expression, replace(opaque_call, typing=self._fixed_typing(expression), typed_by=self._argument_typing(expression, children)))

    def _typed_call[T: ir.Call | ir.OpaquePureFunction | ir.OpaqueExpression](self, expression: Expr, call: T) -> T:
        """`call`, warning `unknown-function` once when it is a function call
        whose result type sqlassert does not know for the dialect: neither one
        the dialect fixes (`_result_type`) nor one that follows an argument's
        (`_argument_typing`). Its value then has no known type, so an equality
        over it binds nothing; the warning names the gap where it is written,
        not as an unknown type further down. Operators, CASE, NULLIF and
        arithmetic are typed by their operands (`rules/value_typing.py`) and
        are not function calls here."""
        untyped = call.typing is None and getattr(call, "typed_by", None) is None
        if not untyped or not isinstance(expression, exp.Func) or isinstance(expression, _OPERAND_TYPED) or id(expression) in self._untyped_calls:
            return call
        self._untyped_calls.add(id(expression))
        name = expression.name if isinstance(expression, exp.Anonymous) else expression.sql_name()
        self._warnings.append(Diagnostic(
            diag.UNKNOWN_FUNCTION,
            f"{name.lower()}() has no result type sqlassert knows in {self.dialect}, so its value has no known type and "
            "an equality on it proves nothing; CAST it to the type it returns",
            _placed(call.origin, expression),
        ))
        return call

    def _checked_comparison(self, comparison: exp.Binary, lower: Callable[[Expr], ir.ScalarExpr]) -> bool:
        """Whether `comparison` compares its operands' values as they are:
        where a failed implicit cast raises, and neither is a composite, which
        may hold a NULL element."""
        return self.semantics.casts_raise and not any(
            self._is_composite(operand, lower) for operand in (comparison.this, comparison.expression)
        )

    def _check_zoned_text(self, comparison: Expr, lower: Callable[[Expr], ir.ScalarExpr], origin: Origin) -> None:
        """Warn of a comparison with a CAST of a zoned timestamp, where it keeps
        its zone: equal instants cast to different text (or dates, or local
        times), so the comparison depends on the zone each value was given."""
        if self.semantics.zoned_timestamp_is_instant or id(comparison) in self._zone_checked:
            return
        self._zone_checked.add(id(comparison))
        operands = [comparison.this, *_as_list(comparison.args.get("expression") or []), *comparison.expressions]
        operands += [comparison.args[key] for key in ("low", "high") if comparison.args.get(key) is not None]
        for operand in operands:
            while isinstance(operand, exp.Paren):
                operand = operand.this
            if not isinstance(operand, exp.Cast) or operand.to.this in _ZONED_TYPES or not isinstance(operand.this, exp.Column):
                continue
            kind = self._declared_type(lower(operand.this))
            if kind is None or kind.this not in _ZONED_TYPES:
                continue
            cast = operand.sql(dialect=self.dialect)
            self._warnings.append(Diagnostic(
                diag.ZONED_TIMESTAMP_CAST,
                f"{cast} is compared, but a {kind.sql(dialect=self.dialect)} keeps the zone it was given in {self.dialect}, "
                "so equal instants cast to different values and the comparison depends on each value's zone: "
                "compare the timestamps themselves, or convert to one zone first (AT TIME ZONE 'UTC')",
                origin,
            ))

    def _composite_comparison(
        self, comparison: Expr, function: ir.Builtin, arguments: tuple[ir.ScalarExpr, ...],
        composites: list[tuple[Expr, ir.ScalarExpr]], origin: Origin,
    ) -> tuple[ir.Builtin, tuple[ir.ScalarExpr, ...]]:
        """A comparison of composites (ARRAYs, ROWs, MAPs), non-null only when
        no element is NULL either: `ARRAY[1, NULL] <> ARRAY[1, NULL]` is NULL in
        Trino. So it also takes each composite operand's Elements, as a
        non-strict, total argument. A composite column or CAST, whose elements
        the SQL does not show, is noted for a warning."""
        assert function.total is not None
        extra = len(composites)
        widened = ir.Builtin(
            name=function.name, strict=function.strict + (False,) * extra, total=function.total + (True,) * extra, injective=False,
        )
        elements = tuple(ir.Elements(origin=argument.origin, operand=argument) for _, argument in composites)
        for value, argument in composites:
            while isinstance(value, exp.Paren):
                value = value.this
            if isinstance(value, (exp.Column, exp.Cast)) and id(value) not in self._composite_comparisons:
                self._composite_comparisons[id(value)] = (origin, comparison.sql(dialect=self.dialect), value.sql(dialect=self.dialect), argument)
        return widened, arguments + elements

    def _composite_warnings(self) -> list[Diagnostic]:
        """A warning for each composite operand whose elements no NOT NULL
        ELEMENTS declaration covers, on it or on a column it passes on from."""
        declared = {column for item in self._declarations if isinstance(item, NonNullElements) for column in item.columns}
        warnings = []
        for origin, comparison, operand, argument in self._composite_comparisons.values():
            expression, covered = argument, False
            while isinstance(expression, ir.ColumnRef) and not covered:
                covered = expression.column in declared
                expression = expression.column.scalar_expr
            if not covered:
                warnings.append(Diagnostic(
                    diag.COMPOSITE_COMPARISON,
                    f"{comparison} compares {operand}, which may hold a NULL element, and a comparison of composites with "
                    "a NULL element may be NULL (it is in Trino), so it is not taken to be non-null: if its elements are "
                    "never NULL, say so with /**DECLARE NOT NULL ELEMENTS(...)**/ on a Select Expression that outputs it",
                    origin,
                ))
        return warnings

    def _is_composite(self, node: Expr, lower: Callable[[Expr], ir.ScalarExpr]) -> bool:
        """Whether the operand may be composite, including unknown column types."""
        match node:
            case exp.Paren() | exp.Nullif():
                return self._is_composite(node.this, lower)
            case exp.Cast():
                return node.to.this in _COMPOSITE_TYPES
            case exp.Column():
                kind = self._declared_type(lower(node))
                return self.dialect in {"trino", "postgres"} if kind is None else kind.this in _COMPOSITE_TYPES
            case exp.Array() | exp.Struct() | exp.Map() | exp.VarMap():
                return True
            case exp.Coalesce():
                return any(self._is_composite(each, lower) for each in (node.this, *node.expressions))
            case exp.Case():
                arms = [arm.args["true"] for arm in node.args.get("ifs") or ()]
                default = node.args.get("default")
                return any(self._is_composite(each, lower) for each in (*arms, *([default] if default is not None else [])))
            case exp.If():
                false = node.args.get("false")
                return any(self._is_composite(each, lower) for each in (node.args["true"], *([false] if false is not None else [])))
            case _:
                return False

    def _is_json(self, node: Expr, lower: Callable[[Expr], ir.ScalarExpr]) -> bool:
        """Whether the operand may be JSON or VARIANT, whose null can cast to SQL NULL."""
        match node:
            case exp.Paren() | exp.Nullif():
                return self._is_json(node.this, lower)
            case exp.Cast():
                return node.to.this in _JSON_TYPES
            case exp.Column():
                kind = self._declared_type(lower(node))
                return kind is None or kind.this in _JSON_TYPES
            case exp.ParseJSON() | exp.JSONExtract() | exp.JSONBExtract() | exp.JSONObject() | exp.JSONArray() | exp.JSONObjectAgg() | exp.JSONArrayAgg():
                return True
            case exp.Coalesce():
                return any(self._is_json(each, lower) for each in (node.this, *node.expressions))
            case exp.Case():
                arms = [arm.args["true"] for arm in node.args.get("ifs") or ()]
                default = node.args.get("default")
                return any(self._is_json(each, lower) for each in (*arms, *([default] if default is not None else [])))
            case exp.If():
                false = node.args.get("false")
                return any(self._is_json(each, lower) for each in (node.args["true"], *([false] if false is not None else [])))
            case _:
                return False

    def _mixed_results(self, expression: exp.Case | exp.If, lower: Callable[[Expr], ir.ScalarExpr]) -> None:
        """Read the results of a CASE or IF (the values it may return, no
        condition) for a Hazard: when they have different declared types the
        engine casts them to a common type (or rejects the query), and a cast
        may lose what told values apart (`'01'` and `'1'` both become 1, a
        large BIGINT a rounded DOUBLE). Integer types only widen, so they mix
        safely. A result whose type is not known is left out, never guessed.
        The type of the CASE itself is the type its results share
        (`rules/value_typing.py`)."""
        kinds: dict[str, str] = {}
        for result in _result_expressions(expression):
            while isinstance(result, exp.Paren):
                result = result.this
            kind: exp.DataType | None = None
            match result:
                case None | exp.Null():
                    continue  # Takes the type of the other results.
                case exp.Column():
                    kind = self._declared_type(lower(result))
                case exp.Cast():
                    kind = result.to
                case exp.Literal(is_string=True):
                    kinds.setdefault("text", "a text literal")
                case _:
                    pass
            if kind is None:
                continue
            family = "integer" if kind.this in exp.DataType.INTEGER_TYPES else "text" if kind.this in exp.DataType.TEXT_TYPES else kind.this.name
            kinds.setdefault(family, kind.sql(dialect=self.dialect))
        select = expression.find_ancestor(exp.Select)
        if len(kinds) < 2 or select is None or (position := marker_position(select)) is None:
            return
        offset, line = position
        self._mixed_cases.append((
            AttachmentSite(_select_label(select), line, offset, True),
            f"{written_sql(expression, self.dialect)} mixes {' and '.join(kinds.values())}",
        ))

    def _declared_type(self, expression: ir.ScalarExpr, *, through_sets: bool = True) -> exp.DataType | None:
        """The type a CREATE TABLE declares for the column `expression` reads,
        through every column that passes it on. A set operation passes on its
        left input's type, which hazard checks want; `through_sets=False`
        stops there instead, for a rewrite that the right input's values must
        also satisfy."""
        while isinstance(expression, ir.ColumnRef):
            column = expression.column
            if not through_sets and column in self._set_outputs:
                return None
            if column in self._declared_types:
                return self._declared_types[column]
            expression = column.scalar_expr
        return None

    def _lower_case(self, case: exp.Case, bindings: tuple[_Binding, ...], *, schema_complete: bool) -> ir.SimpleCase:
        """A simple CASE, and the assertion its marker states, once per CASE."""

        def lower(expression: Expr) -> ir.ScalarExpr:
            return self._lower_expression(expression, bindings, schema_complete=schema_complete)

        arms = case.args.get("ifs") or ()
        default = case.args.get("default")
        origin = self._placed(case)
        lowered = ir.SimpleCase(
            origin=origin,
            operand=lower(case.this),
            whens=tuple(lower(arm.this) for arm in arms),
            thens=tuple(lower(arm.args["true"]) for arm in arms),
            # A missing ELSE shares the CASE's origin, which marks it missing.
            default=lower(default) if default is not None else ir.NullLiteral(origin=origin),
        )
        if id(case) not in self._sited_cases:
            self._sited_cases.add(id(case))
            self._add_attachment_site(case, f"CASE {case.this.sql(dialect=self.dialect)}", lowered)
        span = exhaustive_span(case)
        if span is not None and id(case) not in self._handled_cases:
            self._handled_cases.add(id(case))
            origin = Origin.marked(case.sql(dialect=self.dialect), span)
            self._assertions.append(ir.Assertion(origin=origin, property=ExhaustiveCase(case=lowered)))
        return lowered

    def _opaque_relation(self, source: Expr, names=()) -> ir.OpaqueRelation:
        origin = self._origin(source)
        return ir.OpaqueRelation(
            origin=origin,
            output_columns=self._opaque_output_columns(names, origin),
            is_schema_complete=False,
            description=source.sql(dialect=self.dialect),
        )

    # Assertions and diagnostics --------------------------------------------

    def _register_column_markers(self, relation: ir.RelationExpr, select: exp.Query) -> None:
        for marker in column_markers(select):
            kind, columns, line = marker.kind, marker.columns, marker.span.line
            self._handled_column_markers.add(id(marker))
            origin = Origin.marked(select.sql(dialect=self.dialect), marker.span)
            # A name the output repeats (as a star over a derived table that does), or one an engine may give a repeat, is ambiguous.
            by_name, duplicates, unknown = named_columns(relation.output_columns, (*columns, *marker.dependent))
            if duplicates:
                self._diagnostics.append(Diagnostic(
                    diag.UNRESOLVED_ASSERTED_COLUMN, f"output names {quoted_all(duplicates)} are ambiguous; use distinct aliases", origin,
                ))
                continue
            if unknown and relation.is_schema_complete:
                self._diagnostics.append(
                    Diagnostic(
                        diag.UNKNOWN_ASSERTED_COLUMN,
                        f"the {MARKER_NOUNS[kind]} on line {line} names {', '.join(unknown)}, which is not among this Select Expression's own output columns",
                        origin,
                    )
                )
                continue
            if unknown:
                # The column may exist in a source whose columns are unknown,
                # so it is neither absent nor something to state a Property of.
                self._diagnostics.append(
                    Diagnostic(
                        diag.UNRESOLVED_ASSERTED_COLUMN,
                        f"the {MARKER_NOUNS[kind]} on line {line} names {', '.join(unknown)}, which cannot be resolved: "
                        "this Select Expression reads a relation whose columns are unknown (declare it with CREATE TABLE)",
                        origin,
                    )
                )
                continue
            members = frozenset(by_name[column.lower()] for column in columns)
            dependent = frozenset(by_name[column.lower()] for column in marker.dependent)
            match kind:
                case "foreign-key" | "declared-foreign-key":
                    self._marker_references.append(_MarkerReference(
                        marker, kind, origin, tuple(by_name[column.lower()] for column in columns),
                        self._marker_targets[id(marker)], len(self._assertions),
                    ))
                case "unique":
                    self._assertions.append(ir.Assertion(origin=origin, property=UniqueSet(columns=members)))
                case "key":
                    self._assertions.append(ir.Assertion(origin=origin, property=NonNullUniqueSet(columns=members)))
                case "not-null":
                    self._assertions.append(ir.Assertion(origin=origin, property=NonNullColumns(columns=members)))
                case "declared-unique":
                    self._declarations.append(UniqueSet(columns=members))
                case "declared-key":
                    # Non-nullness is declared per column too, so it outlives
                    # projections that drop part of a composite key.
                    self._declarations.append(NonNullUniqueSet(columns=members))
                    self._declarations.extend(NonNullColumn(column=column) for column in members)
                case "declared-not-null":
                    self._declarations.extend(NonNullColumn(column=column) for column in members)
                case "not-null-elements":
                    self._assertions.append(ir.Assertion(origin=origin, property=NonNullElements(columns=members)))
                case "declared-not-null-elements":
                    # One per column, so each column's elements are known on their own.
                    self._declarations.extend(NonNullElements(columns=frozenset({column})) for column in members)
                case "determines":
                    property = FunctionalDependency(determinant=members, dependent=dependent)
                    self._assertions.append(ir.Assertion(origin=origin, property=property))
                case "declared-determines":
                    self._declarations.append(FunctionalDependency(determinant=members, dependent=dependent))
                case "enum" | "declared-enum":
                    column, = members
                    values = frozenset(marker.values)
                    domain = EnumeratedDomain(column=column, values=values)
                    if kind == "enum":
                        self._assertions.append(ir.Assertion(origin=origin, property=domain))
                    else:
                        self._declarations.append(domain)
                case _:
                    assert_never(kind)

    def _add_attachment_site(self, node: exp.Join | exp.Case, label: str, relation: ir.Join | ir.SimpleCase) -> None:
        """The site before a JOIN or simple CASE."""
        position = marker_position(node)
        if position is not None:
            offset, line = position
            site = AttachmentSite(label, line, offset, False)
            self._attachment_sites.append((site, relation))
            if isinstance(node, exp.Join):
                self._syntax[site] = node

    def _add_query_site(
        self, query: exp.Select | exp.SetOperation, relation: ir.RelationExpr, written: exp.Select | None,
        sort_keys: tuple[ir.OutputColumn, ...] | None,
    ) -> None:
        """The site after the last token of `query`, with the Select written
        there and its ORDER BY keys. A marker there marks the whole of the
        set operation `query` is the last operand of, if it ends there too:
        then `query` has no site of its own, and waits in `_ending` for the
        set operation to take it."""
        position = marker_position(query)
        if position is None:
            return
        offset, line = position
        if _ended_set_operation(query, offset) is not None:
            self._ending[offset] = (relation, written)
            return
        site = AttachmentSite(_select_label(query), line, offset, True)
        self._attachment_sites.append((site, relation))
        if written is not None:
            self._syntax[site] = written
        self._site_sort_keys[site] = sort_keys

    def _link_marker_references(self) -> None:
        """Lower each Foreign Key marker's referenced relation, then state the
        marker's Property; assertions keep the place their marker was written."""
        placed: list[tuple[int, ir.Assertion]] = []
        while self._marker_references:
            pending = self._marker_references.pop(0)
            target = self._resolve_symbol(pending.target)
            marker = pending.marker
            referenced = self._columns_named(target, marker.referenced_columns)
            if referenced is None:
                self._diagnostics.append(Diagnostic(
                    diag.UNKNOWN_REFERENCED_COLUMN,
                    f"the {MARKER_NOUNS[marker.kind]} on line {marker.span.line} references "
                    f"{target.name}({quoted_all(marker.referenced_columns)}), but {target.name} has no column "
                    f"{quoted_all(_missing(target, marker.referenced_columns))}",
                    pending.origin,
                ))
                continue
            match pending.kind:
                case "foreign-key":
                    placed.append((pending.position, ir.Assertion(
                        origin=pending.origin, property=ForeignKey(columns=pending.columns, referenced_columns=referenced),
                    )))
                case "declared-foreign-key":
                    self._declarations.append(ReferentialCoverage(columns=pending.columns, referenced_columns=referenced))
                case _:
                    assert_never(pending.kind)
        # Descending, so earlier positions stay valid; ties keep written order.
        for position, assertion in reversed(placed):
            self._assertions.insert(position, assertion)

    def _link_constraint_references(self) -> None:
        for reference in self._constraint_references:
            table = self._resolve_symbol(reference.table)
            target = self._resolve_symbol(reference.target)
            target_names = reference.target_columns
            if target_names is None:
                if reference.target.statement is None:
                    continue  # An undeclared table's primary key is unknown.
                target_names = _primary_key(reference.target)
                if target_names is None:
                    self._diagnostics.append(Diagnostic(
                        diag.UNKNOWN_REFERENCED_COLUMN,
                        f"a foreign key of {table.name} references {target.name} without columns, "
                        f"and {target.name} declares no primary key",
                        reference.origin,
                    ))
                    continue
            columns = self._columns_named(table, reference.columns)
            if columns is None or len(reference.columns) != len(target_names):
                self._diagnostics.append(Diagnostic(
                    diag.INVALID_FOREIGN_KEY_CONSTRAINT,
                    f"a foreign key of {table.name} must pair columns of its own with equally many columns of "
                    f"{target.name}: ({quoted_all(reference.columns)}) references ({quoted_all(target_names)})",
                    reference.origin,
                ))
                continue
            referenced = self._columns_named(target, target_names)
            if referenced is None:
                self._diagnostics.append(Diagnostic(
                    diag.UNKNOWN_REFERENCED_COLUMN,
                    f"a foreign key of {table.name} references {target.name}({quoted_all(target_names)}), "
                    f"but {target.name} has no column {quoted_all(_missing(target, target_names))}",
                    reference.origin,
                ))
                continue
            trust = self._key_trust(reference.node, reference.table, reference.columns)
            if trust is not None:
                (self._knowledge if trust == "enforced" else self._declarations).append(
                    ReferentialCoverage(columns=columns, referenced_columns=referenced)
                )

    def _columns_named(self, relation: ir.RelationExpr, names: Iterable[str]) -> tuple[ir.OutputColumn, ...] | None:
        names = tuple(names)
        found, ambiguous, unknown = named_columns(relation.output_columns, names)  # As a marker names them.
        return None if ambiguous or unknown else tuple(found[name.lower()] for name in names)

    def _report_cycle(self, symbol: _Symbol, table: exp.Table) -> None:
        if symbol in self._reported_cycles:
            return
        self._reported_cycles.add(symbol)
        self._diagnostics.append(
            Diagnostic(
                diag.RECURSIVE_VIEW_DEFINITION,
                f"view {symbol.name.lower()} is defined recursively, which is not supported",
                Origin(SQL, table.sql(dialect=self.dialect)),
            )
        )

    def _report_unanalyzed(self, ast: ParsedProgram) -> None:
        for join in _asserted_joins(ast):
            origin, kind = join_origin(join, self.dialect), join_marker_kind(join)
            if id(join) in self._handled_joins:
                continue
            assert kind is not None, "every asserted join records its marker kind"
            self._diagnostics.append(
                Diagnostic(
                    diag.UNANALYZED_ASSERTION,
                    f"the {JOIN_MARKER_NOUNS[kind]} assertion on line {origin.line} "
                    "is in a part of the program this analysis does not model",
                    origin,
                )
            )
        for case in _asserted_cases(ast):
            if id(case) in self._handled_cases:
                continue
            span = exhaustive_span(case)
            assert span is not None, "every asserted case records its marker span"
            self._diagnostics.append(
                Diagnostic(
                    diag.UNANALYZED_ASSERTION,
                    f"the exhaustive assertion on line {span.line} is in a part of the program this analysis does not model",
                    Origin.marked(case.sql(dialect=self.dialect), span),
                )
            )
        for select in _asserted_selects(ast):
            for marker in column_markers(select):
                if id(marker) in self._handled_column_markers:
                    continue
                self._diagnostics.append(
                    Diagnostic(
                        diag.UNANALYZED_ASSERTION,
                        f"the {MARKER_NOUNS[marker.kind]} on line {marker.span.line} is in a part of the program this analysis does not model",
                        Origin.marked(select.sql(dialect=self.dialect), marker.span),
                    )
                )

    def _table_knowledge(self, relation: ir.NamedRelation, symbol: _Symbol) -> None:
        """A declared table's ENUM types, NOT NULL columns, keys and CHECK
        domains: Knowledge where the dialect enforces them, Property
        Declarations where they are trusted (`_key_trust`)."""
        statement = symbol.statement
        if statement is None:
            return
        columns = {column.name.lower(): column for column in relation.output_columns}
        non_null = {column.lower() for column in symbol.not_null}
        # Each key's columns, its constraint, and whether it is a primary key.
        keys: list[tuple[tuple[str, ...], Expr, bool]] = []
        checks: list[exp.CheckColumnConstraint] = []
        for definition in statement.this.find_all(exp.ColumnDef):
            domain = _enum_type_values(definition, self.semantics)
            if domain is not None and definition.name.lower() in columns:
                self._knowledge.append(EnumeratedDomain(column=columns[definition.name.lower()], values=domain))
            for constraint in definition.constraints:
                match constraint.args.get("kind"):
                    case exp.NotNullColumnConstraint() as not_null if not not_null.args.get("allow_null"):
                        non_null.add(definition.name.lower())
                    case exp.PrimaryKeyColumnConstraint() as key:
                        keys.append(((definition.name,), key, True))
                    case exp.UniqueColumnConstraint() as key:
                        keys.append(((definition.name,), key, False))
                    case exp.CheckColumnConstraint() as check:
                        checks.append(check)
                    case _:
                        pass  # Other column constraints state nothing about keys or NULL.
        for constraint in _table_constraints(symbol):
            if isinstance(constraint, exp.CheckColumnConstraint):
                checks.append(constraint)
                continue
            constrained = _table_level_unique_columns(constraint)
            if constrained is not None:
                keys.append((constrained, constraint, isinstance(constraint, exp.PrimaryKey)))
        self._knowledge.extend(NonNullColumn(column=columns[name]) for name in sorted(non_null) if name in columns)
        for column_names, constraint, primary in keys:
            members = tuple(columns[name.lower()] for name in column_names if name.lower() in columns)
            if len(members) != len(column_names):
                continue
            trust = self._key_trust(constraint, symbol, column_names)
            if trust is None:
                continue
            facts: list[Property] = [UniqueSet(columns=frozenset(members))]
            if primary and (trust == "declared" or self.semantics.primary_key_not_null):
                facts.extend(NonNullColumn(column=member) for member in members if member.name.lower() not in non_null)
            (self._knowledge if trust == "enforced" else self._declarations).extend(facts)
        for parts, index in symbol.expression_keys:
            members = self._expression_key(relation, parts, index)
            if members is None:
                continue
            names = tuple(member.name for member in members)
            trust = self._key_trust(exp.UniqueColumnConstraint(), symbol, names)
            if trust is not None:
                (self._knowledge if trust == "enforced" else self._declarations).append(UniqueSet(columns=frozenset(members)))
        for check in checks:
            self._check_knowledge(check, symbol, columns)

    def _check_knowledge(self, check: exp.CheckColumnConstraint, symbol: _Symbol, columns: dict[str, ir.OutputColumn]) -> None:
        """A CHECK constraint's Enumerated Domains (`_check_domains`), or a
        warning that its shape states none sqlassert reads."""
        domains = _check_domains(check.this, self.semantics)
        if domains is None or not all(name in columns for name, _ in domains):
            assert symbol.statement is not None
            self._warnings.append(Diagnostic(
                diag.IGNORED_CHECK_CONSTRAINT,
                f"CHECK ({check.this.sql(dialect=self.dialect)}) of {symbol.name} is ignored: only col IN (...) and col = v, "
                "with literal values, joined by AND, give a column's values",
                self._origin(check, _source_line(check) or _source_line(symbol.statement)),
            ))
            return
        trust = self._key_trust(check, symbol, tuple(dict.fromkeys(name for name, _ in domains)))
        if trust is None:
            return
        facts = [EnumeratedDomain(column=columns[name], values=values) for name, values in domains]
        (self._knowledge if trust == "enforced" else self._declarations).extend(facts)

    def _expression_key(
        self, relation: ir.NamedRelation, parts: list[Expr], index: exp.Create
    ) -> tuple[ir.OutputColumn, ...] | None:
        """The columns a unique index over `parts` makes a Unique Set, or None
        (diagnosed) when it makes none.

        Two rows equal and non-null on the columns the parts read would give
        equal index keys, which the index forbids, when every part is a pure
        function of its columns (equal inputs, equal keys: so only over columns
        whose equal values are identical; under a case-insensitive collation
        `'A' = 'a'` yet their bytes differ) and total in them (a NULL key part
        exempts the row: `nullif(email, '')` lets every '' through). No
        injectivity is needed: `lower(email)` unique makes `email` unique."""
        bindings = tuple(_Binding(relation.name.lower(), column.name.lower(), column) for column in relation.output_columns)
        found: dict[ir.OutputColumn, None] = {}
        for part in parts:
            lowered = self._lower_expression(part, bindings, schema_complete=relation.is_schema_complete)
            inputs = ir.determinants(lowered)
            text = part.sql(dialect=self.dialect)
            if inputs is None:
                problem = f"{text} is not a function of the table's columns"
            elif not ir.total(lowered):
                problem = f"{text} may be NULL where its columns are not, which exempts the row from the index"
            elif not all(column in relation.output_columns and column.typing is not None and column.typing.identity_comparison for column in inputs):
                problem = f"{text} reads a column whose equal values may differ (a float, or text under a collation)"
            else:
                found.update(dict.fromkeys(inputs))
                continue
            self._unsupported_create(index, f"a unique index whose key states no Unique Set ({problem})")
            return None
        return tuple(found)

    def _key_trust(self, constraint: Expr, symbol: _Symbol, columns: tuple[str, ...]) -> Literal["enforced", "declared"] | None:
        """Whether a key or foreign key constraint holds: enforced by the
        database (Knowledge), trusted by its author (a Property Declaration:
        marked `RELY`, or any unenforced one under `trust_unenforced_keys`),
        or neither, which a warning reports. An unenforced one is never
        Knowledge, so never proves anything by itself (ADR 0005)."""
        assert symbol.statement is not None
        foreign = isinstance(constraint, exp.ForeignKey | exp.Reference)
        check = isinstance(constraint, exp.CheckColumnConstraint)
        reference = constraint.args.get("reference") if isinstance(constraint, exp.ForeignKey) else constraint
        options = {str(option).upper() for option in (reference.args.get("options") or ())} if isinstance(reference, Expr) else set()
        meaning = self.semantics
        reason = None
        if "NOT ENFORCED" in options:
            reason = "it is declared NOT ENFORCED"
        elif id(constraint) in self._unvalidated:
            reason = "ALTER TABLE ... NOT VALID added it, so rows already in the table were never checked"
        elif "DEFERRABLE" in options or "INITIALLY DEFERRED" in options:
            reason = "it is DEFERRABLE, so a transaction may see it violated"
        elif (meaning.check_constraints if check else meaning.foreign_keys if foreign else meaning.unique_keys) != "enforced":
            reason = f"{self.dialect} does not enforce it"
        elif isinstance(constraint, exp.Reference) and not meaning.inline_references:
            reason = f"{self.dialect} before 9.0 ignores a column-level REFERENCES"
        elif foreign and meaning.foreign_key_engines is not None and (engine := _engine(symbol)) not in meaning.foreign_key_engines:
            reason = (
                f"ENGINE={engine} does not enforce foreign keys" if engine is not None
                else "its table names no ENGINE, and the server's default_storage_engine may not enforce foreign keys"
            )
        if reason is None:
            return "enforced"
        if ("RELY" in options and meaning.rely) or self.trust_unenforced_keys:
            return "declared"
        kind = "check constraint" if check else "foreign key" if foreign else "primary key" if isinstance(constraint, exp.PrimaryKey | exp.PrimaryKeyColumnConstraint) else "unique constraint"
        fixes = ["mark it RELY"] if meaning.rely and not check else []
        if foreign and meaning.foreign_key_engines is not None and _engine(symbol) is None:
            fixes.append("write ENGINE=InnoDB")
        fixes.append("analyze with trust_unenforced_keys=True")
        self._warnings.append(Diagnostic(
            diag.UNENFORCED_CONSTRAINT,
            f"the {kind} ({quoted_all(columns)}) of {symbol.name} is not Knowledge, since {reason}: "
            f"if the data satisfies it, {' or '.join(fixes)}",
            self._origin(constraint, _source_line(constraint) or _source_line(symbol.statement)),
        ))
        return None

    def _placed(self, node: Expr) -> Origin:
        """`node`'s Origin with where it is written, for a relation an
        explanation points at (`rules/causes`)."""
        return _placed(self._origin(node), node)

    def _origin(self, node: Expr, line: int | None = None) -> Origin:
        # A star's expansion names a merged USING column by a qualifier no SQL can write (`_merge_using`).
        return Origin(SQL, written_sql(node, self.dialect).replace(_USING_QUALIFIER, "using"), line)


def _placed(origin: Origin, node: Expr | None) -> Origin:
    """`origin` with the span where `node` is written, when it has one."""
    span = written_at(node) if node is not None else None
    return origin if span is None else replace(origin, line=span.line, span=span)


def _pass_output_columns(inputs: tuple[ir.OutputColumn, ...], origin: Origin) -> tuple[ir.OutputColumn, ...]:
    return tuple(
        ir.OutputColumn(origin=origin, name=column.name, scalar_expr=ir.ColumnRef(origin=origin, column=column))
        for column in inputs
    )


def _source_line(node: Expr) -> int | None:
    """The first source line of `node`, from the positions SQLGlot keeps on its tokens."""
    lines = [descendant.meta["line"] for descendant in node.walk() if "line" in descendant.meta]
    return min(lines, default=None)


def _subquery_conjunct(conjunct: Expr) -> tuple[ir.JoinKind, exp.Select, Expr | None] | None:
    """A WHERE conjunct lowered as a filtering join: its kind, the subquery,
    and the IN operand (None for EXISTS)."""
    match conjunct:
        case exp.Exists(this=exp.Select() as select):
            return "semi", select, None
        case exp.Not(this=exp.Exists(this=exp.Select() as select)):
            return "anti", select, None
        case exp.In(this=operand, args={"query": exp.Subquery() as subquery}) if not isinstance(operand, exp.Tuple):
            body = _unwrap_query(subquery)
            return ("semi", body, operand) if isinstance(body, exp.Select) else None
        case _:
            return None


# The function each hash node is, as `DialectSemantics.hash_functions` names it.
_HASH_NAMES = {
    "MD5": "md5", "SHA": "sha1", "SHA2": "sha256", "MD5Digest": "md5 digest", "SHA1Digest": "sha1 digest", "SHA2Digest": "sha256 digest",
}


@cache
def dialect_builtins(meaning: DialectSemantics) -> dict[type[Expr], tuple[ir.Builtin, tuple[str, ...]]]:
    """Each modelled Builtin, by the SQLGlot node it lowers from (exactly that
    type: TRY_CAST, a subclass of CAST, may be NULL for a value), with the
    argument keys its parameters come from, a list key in place of a variadic
    Builtin's repeated parameter, as a dialect's semantics define it
    (`dialects.py`; `scripts/certify_dialects.py` probes each Builtin fact).

    Comparisons, LIKE, NOT, BETWEEN and the bitwise operators are never NULL
    for non-null arguments where a failed implicit cast raises (`casts_raise`;
    in Hive `1 < 'x'` is NULL). Arithmetic and CAST only
    where they raise an error rather than return NULL (`checked_arithmetic`:
    SQLite turns a NaN into NULL, MySQL a bad date CAST), and division and
    remainder only where division by zero raises too (`checked_division`).
    A CAST from JSON is not total anywhere (`convert._is_json`): JSON `null`
    is a value that casts to NULL. `+`, `-` and negation are injective in every
    dialect: values are assumed to stay in range (ADR 0007). `||`, `concat()`, `concat_ws()`, `greatest()`, `least()` and
    subscripts (`xs[1]`) as each dialect treats NULL (MySQL's `||` is OR)."""
    checked = meaning.checked_arithmetic
    casts = meaning.casts_raise

    def builtin(name: str, arity: int, *, total: bool = True, injective: bool = False) -> ir.Builtin:
        return ir.Builtin(name=name, strict=(True,) * arity, total=(True,) * arity if total else None, injective=injective)

    binary = {
        exp.NEQ: "<>", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.Like: "LIKE", exp.ILike: "ILIKE",
        exp.BitwiseAnd: "&", exp.BitwiseOr: "|", exp.BitwiseXor: "^", exp.BitwiseLeftShift: "<<", exp.BitwiseRightShift: ">>",
    }
    division = {exp.Div: "/", exp.IntDiv: "//", exp.Mod: "%"}
    builtins: dict[type[Expr], tuple[ir.Builtin, tuple[str, ...]]] = {
        **{node: (builtin(name, 2, total=casts), ("this", "expression")) for node, name in binary.items()},
        exp.Mul: (builtin("*", 2, total=checked), ("this", "expression")),
        **{node: (builtin(name, 2, total=meaning.checked_division), ("this", "expression")) for node, name in division.items()},
        **{node: (builtin(name, 2, total=checked, injective=True), ("this", "expression")) for node, name in {exp.Add: "+", exp.Sub: "-"}.items()},
        exp.Neg: (builtin("unary -", 1, total=checked, injective=True), ("this",)),
        exp.Not: (builtin("NOT", 1, total=casts), ("this",)),
        exp.BitwiseNot: (builtin("~", 1, total=casts), ("this",)),
        exp.Cast: (builtin("CAST", 1, total=checked), ("this",)),
        # `1 BETWEEN NULL AND 0` is FALSE.
        exp.Between: (ir.Builtin(name="BETWEEN", strict=(True, False, False), total=(True, True, True) if casts else None, injective=False), ("this", "low", "high")),
        # Text functions take any value as text, so no cast fails. `trim(' ')`
        # is '', which is NULL where '' is.
        exp.Lower: (builtin("lower", 1), ("this",)),
        exp.Upper: (builtin("upper", 1), ("this",)),
        exp.Length: (builtin("length", 1), ("this",)),
        exp.Trim: (builtin("trim", 1, total=not meaning.empty_string_is_null), ("this",)),
        # A number read from bad text is an error only where a bad CAST is
        # (SQLite's `floor('x')` is NULL though its comparisons raise).
        exp.Abs: (builtin("abs", 1, total=checked), ("this",)),
        exp.Floor: (builtin("floor", 1, total=checked), ("this",)),
        exp.Ceil: (builtin("ceil", 1, total=checked), ("this",)),
        # NULL when its arguments are equal; NULL only through the first otherwise.
        exp.Nullif: (ir.Builtin(name="nullif", strict=(True, False), total=None, injective=False), ("this", "expression")),
    }
    for node in meaning.hash_functions:
        builtins[getattr(exp, node)] = (builtin(_HASH_NAMES[node], 1), ("this",))
    match meaning.pipes:
        case "strict":
            builtins[exp.DPipe] = (builtin("||", 2), ("this", "expression"))
        case "lenient":
            builtins[exp.DPipe] = (ir.Builtin(name="||", strict=(False, False), total=(True, True), injective=False), ("this", "expression"))
        case None:
            pass
        case _:
            assert_never(meaning.pipes)
    match meaning.concat:
        case "strict":
            builtins[exp.Concat] = (
                ir.BuiltinVariadic(name="concat", strict=(), total=(), injective=False, repeated_strict=True, repeated_total=True), ("expressions",),
            )
        case "skips-null":
            # `concat(NULL)` is ''.
            builtins[exp.Concat] = (
                ir.BuiltinVariadic(name="concat", strict=(), total=(), injective=False, repeated_strict=False, repeated_total=False), ("expressions",),
            )
        case None:
            pass
        case _:
            assert_never(meaning.concat)
    match meaning.greatest:
        case "skips-null":
            # NULL only when every argument is: `greatest(NULL, 1)` is 1.
            for node, name in {exp.Greatest: "greatest", exp.Least: "least"}.items():
                builtins[node] = (
                    ir.BuiltinVariadic(
                        name=name, strict=(False,), total=None, injective=False, repeated_strict=False, repeated_total=False, skips_null=True,
                    ),
                    ("this", "expressions"),
                )
        case "strict":
            # NULL when any argument is: `greatest(NULL, 1)` is NULL.
            for node, name in {exp.Greatest: "greatest", exp.Least: "least"}.items():
                builtins[node] = (
                    ir.BuiltinVariadic(name=name, strict=(True,), total=None, injective=False, repeated_strict=True, repeated_total=False),
                    ("this", "expressions"),
                )
        case None:
            pass
        case _:
            assert_never(meaning.greatest)
    if meaning.subscript_strict:
        # NULL for a NULL list, and for an index out of range or a NULL element.
        builtins[exp.Bracket] = (ir.Builtin(name="[]", strict=(True, False), total=None, injective=False), ("this", "expressions"))
    match meaning.concat_ws:
        case "strict":
            builtins[exp.ConcatWs] = (
                ir.BuiltinVariadic(name="concat_ws", strict=(True,), total=(True,), injective=False, repeated_strict=True, repeated_total=True),
                ("expressions",),
            )
        case "skips-null":
            # NULL values are skipped: `concat_ws(',', NULL)` is ''.
            builtins[exp.ConcatWs] = (
                ir.BuiltinVariadic(name="concat_ws", strict=(True,), total=(True,), injective=False, repeated_strict=False, repeated_total=False),
                ("expressions",),
            )
        case None:
            pass
        case _:
            assert_never(meaning.concat_ws)
    return builtins


def _as_list(value: Expr | list[Expr]) -> list[Expr]:
    return value if isinstance(value, list) else [value]


def _disjuncts(predicate: Expr) -> list[Expr]:
    """The operands of a predicate's top-level ORs, parentheses removed."""
    while isinstance(predicate, exp.Paren):
        predicate = predicate.this
    if isinstance(predicate, exp.Or):
        return _disjuncts(predicate.this) + _disjuncts(predicate.expression)
    return [predicate]


def _and(parts: tuple[ir.ScalarExpr, ...], origin: Origin) -> ir.ScalarExpr | None:
    """The AND of `parts`: None for none, the part itself for one."""
    match parts:
        case ():
            return None
        case (part,):
            return part
        case _:
            return ir.And(origin=origin, parts=parts)


def _conjuncts(predicate: Expr) -> list[Expr]:
    """The operands of a predicate's top-level ANDs, parentheses removed."""
    while isinstance(predicate, exp.Paren):
        predicate = predicate.this
    if isinstance(predicate, exp.And):
        return _conjuncts(predicate.this) + _conjuncts(predicate.expression)
    return [predicate]


def _filter_conjuncts(predicate: Expr) -> list[Expr]:
    """The conjuncts of a WHERE, ON or HAVING condition, each `p IS TRUE` as
    `p`'s own: a filter keeps only the rows where its condition is TRUE, where
    `p IS TRUE` is TRUE exactly when `p` is. Not in a value, where `p IS TRUE`
    is FALSE, not NULL, on a NULL `p`."""
    found: list[Expr] = []
    for conjunct in _conjuncts(predicate):
        if isinstance(conjunct, exp.Is) and isinstance(conjunct.expression, exp.Boolean) and conjunct.expression.this:
            found.extend(_filter_conjuncts(conjunct.this))
        else:
            found.append(conjunct)
    return found


def _direct_sources(select: exp.Select) -> list[Expr]:
    """The sources of `select`'s FROM, those of a parenthesized join in place of it."""
    source = _from_source(select)
    return _flattened(([] if source is None else [source]) + [join.this for join in select.args.get("joins") or ()])


def _flattened(sources: list[Expr]) -> list[Expr]:
    flat: list[Expr] = []
    for source in sources:
        nested = _nested_join(source)
        flat.extend([source] if nested is None else _flattened([nested[0], *(join.this for join in nested[1])]))
    return flat


def _all_joins(select: exp.Select) -> list[exp.Join]:
    """The joins of `select`'s FROM, those inside a parenthesized join included."""
    return [join for joins, _ in _join_levels(select) for join in joins]


def _join_levels(select: exp.Select) -> list[tuple[list[exp.Join], list[Expr]]]:
    """The joins of `select`'s FROM and of each parenthesized join in it, each
    list with the sources it joins, flattened: a USING column is one of theirs."""
    source = _from_source(select)
    levels: list[tuple[list[exp.Join], list[Expr]]] = [(list(select.args.get("joins") or ()), _direct_sources(select))]
    pending: list[Expr | None] = [source, *(join.this for join in select.args.get("joins") or ())]
    while pending:
        source = pending.pop()
        nested = _nested_join(source) or _aliased_join(source)
        if nested is not None:
            first, joins = nested
            levels.append((joins, _flattened([first, *(join.this for join in joins)])))
            pending.extend([first, *(join.this for join in joins)])
    return levels


def _nested_join(source: Expr | None) -> tuple[Expr, list[exp.Join]] | None:
    """A parenthesized join, `(a JOIN b ON ...)` without an alias: its first
    source, which SQLGlot hangs the joins on, and those joins. Its columns keep
    the names and qualifiers of its sources. Not with an alias, which DuckDB
    reads as a subquery renaming repeated names (`x`, `x_1`) and other dialects
    as names that may be ambiguous."""
    if not isinstance(source, exp.Subquery) or any(value for key, value in source.args.items() if key not in {"this", "joins"}):
        return None
    first = source.this
    if not isinstance(first, exp.Table | exp.Subquery) or not first.args.get("joins"):
        return None
    return first, list(first.args["joins"])


def _aliased_join(source: Expr | None) -> tuple[Expr, list[exp.Join]] | None:
    """A parenthesized join with an alias, `(a JOIN b ON ...) AS x`, perhaps
    naming its columns: its first source and its joins, as `_nested_join`."""
    if not isinstance(source, exp.Subquery) or not source.alias or any(
        value for key, value in source.args.items() if key not in {"this", "alias"}
    ):
        return None
    first = source.this
    if not isinstance(first, exp.Table | exp.Subquery) or not first.args.get("joins"):
        return None
    return first, list(first.args["joins"])


def _hidden_sources(source: Expr) -> list[Expr]:
    """The sources inside an aliased parenthesized join, at any depth: their
    names are visible only inside it."""
    nested = _aliased_join(source)
    if nested is None:
        return []
    inner = _flattened([nested[0], *(join.this for join in nested[1])])
    return [*inner, *(hidden for source in inner for hidden in _hidden_sources(source))]


def _asserted_joins(ast: ParsedProgram) -> list[exp.Join]:
    statements = (*ast.create_statements, ast.root_select)
    return [
        join for statement in statements if statement is not None
        for join in statement.find_all(exp.Join) if assertion_span(join) is not None
    ]


def _asserted_selects(ast: ParsedProgram) -> list[exp.Query]:
    statements = (*ast.create_statements, ast.root_select)
    return [
        select for statement in statements if statement is not None
        for select in statement.find_all(exp.Select, exp.SetOperation) if column_markers(select)
    ]



def _asserted_cases(ast: ParsedProgram) -> list[exp.Case]:
    statements = (*ast.create_statements, ast.root_select)
    return [
        case for statement in statements if statement is not None
        for case in statement.find_all(exp.Case) if exhaustive_span(case) is not None
    ]


def _table_level_unique_columns(constraint: Expr) -> tuple[str, ...] | None:
    if isinstance(constraint, exp.PrimaryKey):
        return tuple(identifier.name for identifier in constraint.expressions)
    if isinstance(constraint, exp.UniqueColumnConstraint) and isinstance(constraint.this, exp.Schema):
        return tuple(identifier.name for identifier in constraint.this.expressions)
    return None


def _table_constraints(symbol: _Symbol) -> list[Expr]:
    """A declared table's table-level constraints, named or not: its CREATE
    TABLE's, then those added later."""
    assert symbol.statement is not None
    schema = symbol.statement.this
    own = _unwrap_constraints(schema.expressions) if isinstance(schema, exp.Schema) else []
    return own + symbol.constraints


def _unwrap_constraints(constraints: Iterable[Expr]) -> list[Expr]:
    """`CONSTRAINT name ...` is the constraints it names."""
    return [
        inner for constraint in constraints
        for inner in (constraint.expressions if isinstance(constraint, exp.Constraint) else (constraint,))
    ]


def _is_added_constraint(constraint: Expr) -> bool:
    return (
        isinstance(constraint, exp.PrimaryKey | exp.ForeignKey | exp.CheckColumnConstraint)
        or _table_level_unique_columns(constraint) is not None
    )


def _references(symbol: _Symbol) -> list[tuple[tuple[str, ...], exp.Table, tuple[str, ...] | None, Expr]]:
    """Every `REFERENCES` constraint of a table, column-level and table-level,
    as `(columns, referenced table, referenced columns, node)`. Referenced
    columns are None when omitted, meaning the referenced primary key."""
    found = []
    assert symbol.statement is not None
    for definition in symbol.statement.this.find_all(exp.ColumnDef):
        for constraint in definition.constraints:
            reference = constraint.args.get("kind")
            if isinstance(reference, exp.Reference):
                found.append(((definition.name,), *_reference_target(reference), reference))
    for foreign_key in _table_constraints(symbol):
        if not isinstance(foreign_key, exp.ForeignKey):
            continue
        reference = foreign_key.args.get("reference")
        if isinstance(reference, exp.Reference):
            columns = tuple(identifier.name for identifier in foreign_key.expressions)
            found.append((columns, *_reference_target(reference), foreign_key))
    return found


def _reference_target(reference: exp.Reference) -> tuple[exp.Table, tuple[str, ...] | None]:
    target = reference.this
    if isinstance(target, exp.Schema):
        return target.this, tuple(identifier.name for identifier in target.expressions)
    return target, None


def _primary_key(symbol: _Symbol) -> tuple[str, ...] | None:
    assert symbol.statement is not None
    for definition in symbol.statement.this.find_all(exp.ColumnDef):
        if any(isinstance(constraint.args.get("kind"), exp.PrimaryKeyColumnConstraint) for constraint in definition.constraints):
            return (definition.name,)
    for constraint in _table_constraints(symbol):
        if isinstance(constraint, exp.PrimaryKey):
            return tuple(identifier.name for identifier in constraint.expressions)
    return None


def _missing(relation: ir.RelationExpr, names: Iterable[str]) -> list[str]:
    known = {column.name.lower() for column in relation.output_columns}
    return [name for name in names if name.lower() not in known]


_SUPPORTED_CREATE_KINDS = {"TABLE", "VIEW"}

_TEXT_TYPES = {exp.DataType.Type.VARCHAR, exp.DataType.Type.TEXT}


def _function_key(expression: Expr) -> str:
    """The key of a function call in `DialectSemantics.result_types`: its
    SQLGlot node, or `Anonymous:<lowercase name>` for one SQLGlot does not know."""
    if isinstance(expression, exp.Anonymous):
        return f"Anonymous:{expression.name.lower()}"
    return type(expression).__name__


def _collated(definition: exp.ColumnDef) -> bool:
    """Whether a column is declared with a `COLLATE`."""
    return any(isinstance(constraint.args.get("kind"), exp.CollateColumnConstraint) for constraint in definition.constraints)


def _created_table(statement: exp.Create) -> exp.Table | None:
    target = statement.this
    if isinstance(target, exp.Schema):
        target = target.this
    return target if isinstance(target, exp.Table) else None


def _is_named_table(source: Expr) -> TypeGuard[exp.Table]:
    """A FROM source naming a table, view or CTE. SQLGlot parses a
    table-valued function (`json_each(x)`, `read_parquet('f')`,
    `generate_series(1, 3)`) as a Table whose `this` is the call: its rows
    are opaque, like an UNNEST, and it names no relation."""
    return isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)


def _column_aliases(source: Expr) -> tuple[str, ...]:
    alias = source.args.get("alias")
    return tuple(column.name for column in alias.columns) if isinstance(alias, exp.TableAlias) else ()


def _qualified_name(table: exp.Table) -> str:
    return ".".join(part for part in (table.catalog, table.db, table.name) if part)


def _unwrap_query(body: Expr | None) -> exp.Query | None:
    while isinstance(body, exp.Subquery):
        body = body.this
    return body if isinstance(body, exp.Query) else None


def _arg(node: Expr, name: str) -> Expr | None:
    return node.args.get(f"{name}_") or node.args.get(name)


def _from_source(select: exp.Query) -> Expr | None:
    source = _arg(select, "from")
    return source.this if isinstance(source, exp.From) else None


def _unsupported_grouping(select: exp.Select) -> str | None:
    """The grouping construct that makes `select` opaque, if any."""
    group = select.args.get("group")
    if group is None:
        return None
    if group.args.get("all") and any(_projection_star(item) is not None or item.find(exp.Subquery) for item in select.expressions):
        return "GROUP BY ALL"  # Its keys are the items, which a star or a subquery leaves unknown.
    for key, name in (("grouping_sets", "GROUPING SETS"), ("rollup", "ROLLUP"), ("cube", "CUBE"), ("totals", "WITH TOTALS")):
        if group.args.get(key):
            return name
    for node, name in ((exp.GroupingSets, "GROUPING SETS"), (exp.Rollup, "ROLLUP"), (exp.Cube, "CUBE")):
        if any(isinstance(expression, node) for expression in group.expressions):
            return name
    return None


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


def _unlowered_query(body: Expr | None) -> str:
    """What stands where a query body is expected but is not a SELECT or set
    operation, which is not lowered."""
    while isinstance(body, exp.Subquery):
        body = body.this
    if body is None:
        return "a CTE or view body that is not a SELECT or set operation"
    return "a VALUES list as a query body" if isinstance(body, exp.Values) else f"{body.key.upper()} as a query body"


def _unlowered_source(source: Expr) -> str:
    """Why a FROM source no other construct names lowers opaque."""
    if isinstance(source, exp.Values):
        return "a VALUES list without column names"
    if isinstance(source, exp.Subquery):
        return _unlowered_query(source)
    return f"a {source.key.upper()} source in FROM"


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


def _unsupported_source(source: Expr) -> str | None:
    """The FROM source construct that lowers opaque, if sqlassert does not support it yet."""
    if isinstance(source, exp.Lateral) or source.find(exp.Lateral) is not None:
        return "LATERAL"
    if isinstance(source, exp.Unnest) or source.find(exp.Unnest) is not None:
        return "UNNEST"
    if isinstance(source, exp.Table) and isinstance(source.this, exp.Func):
        return "a table function"
    return None


def _selection_parts(expression: exp.Case | exp.If) -> list[tuple[Expr, bool]]:
    """The expressions a searched CASE or an IF reads, in order, each with
    whether it is a value the expression may return (not a condition)."""
    match expression:
        case exp.Case():
            parts: list[tuple[Expr, bool]] = []
            for arm in expression.args.get("ifs") or ():
                parts.extend([(arm.this, False), (arm.args["true"], True)])
            default = expression.args.get("default")
            return [*parts, *([(default, True)] if default is not None else [])]
        case exp.If():
            false = expression.args.get("false")
            return [(expression.this, False), (expression.args["true"], True), *([(false, True)] if false is not None else [])]
        case _:
            assert_never(expression)


def _result_expressions(expression: exp.Case | exp.If | exp.Coalesce | exp.Nullif) -> list[Expr | None]:
    """The values `expression` may return (None: an absent ELSE, a NULL), not its conditions."""
    match expression:
        case exp.Case():
            return [*(arm.args["true"] for arm in expression.args.get("ifs") or ()), expression.args.get("default")]
        case exp.If():
            return [expression.args.get("true"), expression.args.get("false")]
        case exp.Coalesce():
            return [expression.this, *expression.expressions]
        case exp.Nullif():
            return [expression.this, expression.expression]
        case _:
            assert_never(expression)


def _traced_comparison_type(column: ir.OutputColumn) -> str | None:
    """The declared comparison type of the column `column` passes on; None for
    text not compared by identity."""
    while column.typing is None and isinstance(column.scalar_expr, ir.ColumnRef):
        column = column.scalar_expr.column
    typing = column.typing
    return None if typing is None or typing.text and not typing.binary_text else typing.comparison_type


# The signed integer types, by width (`ir.ValueTyping.integer`).
_INTEGER_RANK = {
    exp.DataType.Type.TINYINT: 0, exp.DataType.Type.SMALLINT: 1, exp.DataType.Type.MEDIUMINT: 2, exp.DataType.Type.INT: 3,
    exp.DataType.Type.BIGINT: 4, exp.DataType.Type.INT128: 5, exp.DataType.Type.INT256: 6,
}

# The floating-point types: REAL, FLOAT and DOUBLE in any spelling.
_FLOATS = {exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE, exp.DataType.Type.UDOUBLE}

# The digits of a number literal past which DuckDB's type for it is a DOUBLE.
_EXACT_LITERAL_DIGITS = 38


# Rows of a VALUES list past which its columns get no Enumerated Domain.
_VALUES_DOMAIN_ROWS = 100
# The integers and decimals whose VALUES column type `_values_type` is certain of.
_VALUES_INTEGER = re.compile(r"-?[0-9]{1,19}")
_VALUES_DECIMAL = re.compile(r"-?[1-9][0-9]{0,17}\.[0-9]{1,18}")

# A grouping key not selected, kept as a hidden Aggregate output: no SQL name can match it.
HIDDEN_GROUPING = "\0grouping"

# A partition key not selected, kept as a hidden output of its QualifyByPartition: no SQL name can match it.
HIDDEN_PARTITION = "\0partition"

# An aggregate HAVING reads that no item writes, a hidden Aggregate output too.
HIDDEN_AGGREGATE = "\0aggregate"

# A USING column's merged binding (`_merge_using`): no qualifier can name it.
_USING_QUALIFIER = "\0using"
# The constructs a star that stays one select item is reported as.
_UNNAMEABLE_STAR = "a star whose columns cannot each be named unambiguously"
_GROUPED_STAR = "a star in a GROUP BY select"
_CONSTANT_PARTITION = "a constant PARTITION BY key"

# A scalar subquery's value binding: no SQL name can match it.
_SCALAR_QUALIFIER = "\0scalar"
# Aggregates whose value over no rows is NULL, so a decorrelated subquery's
# padding is that value. Not count_if, approx_count_distinct and the like: 0.
_EMPTY_NULL_AGGREGATES = (
    exp.Sum | exp.Avg | exp.Min | exp.Max | exp.AnyValue | exp.LogicalAnd | exp.LogicalOr
    | exp.ArgMax | exp.ArgMin | exp.First | exp.Last | exp.Stddev | exp.Variance
)


# A set-returning call's value binding: no SQL name can match it.
_SET_RETURNING_QUALIFIER = "\0rows"

# Calls that return rows, not a value, in a select list: `unnest(arr)`,
# Spark's `explode(arr)`, Postgres's `generate_series(1, 3)`. Not DuckDB's
# `generate_series`, which there returns a list.
_SET_RETURNING = (exp.Explode, exp.Inline, exp.Stack, exp.ExplodingGenerateSeries, exp.Unnest)

# Set-returning functions SQLGlot parses as anonymous calls, by dialect.
_SET_RETURNING_NAMES: dict[str, frozenset[str]] = {
    "postgres": frozenset({
        "generate_subscripts", "json_array_elements", "json_array_elements_text", "json_each", "json_each_text",
        "json_object_keys", "json_populate_recordset", "json_to_recordset", "jsonb_array_elements", "jsonb_array_elements_text",
        "jsonb_each", "jsonb_each_text", "jsonb_object_keys", "jsonb_path_query", "jsonb_populate_recordset", "jsonb_to_recordset",
        "regexp_matches", "regexp_split_to_table", "string_to_table",
    }),
    "spark": frozenset({"json_tuple", "inline_outer"}),
    "databricks": frozenset({"json_tuple", "inline_outer"}),
    "hive": frozenset({"json_tuple", "inline_outer"}),
}


def _set_returning_calls(item: Expr, dialect: str) -> list[Expr]:
    """The outermost set-returning calls a select list item evaluates itself:
    not one inside a subquery, which returns rows of its own."""
    names = _SET_RETURNING_NAMES.get(dialect, frozenset())
    calls: list[Expr] = []

    def returns_rows(node: Expr) -> bool:
        return isinstance(node, _SET_RETURNING) or (isinstance(node, exp.Anonymous) and node.name.lower() in names)

    for node in item.walk(prune=lambda node: isinstance(node, exp.Query | exp.Subquery) or returns_rows(node)):
        if returns_rows(node):
            calls.append(node)
    return calls


def _scalar_subqueries(expression: Expr) -> list[exp.Subquery]:
    """The scalar subqueries `expression` evaluates itself: not one under
    EXISTS, IN, ANY or ALL, nor inside another subquery."""
    found = []
    for node in expression.walk(prune=lambda node: isinstance(node, (exp.Subquery, exp.Query, exp.Exists))):
        if isinstance(node, exp.Subquery) and not isinstance(node.parent, (exp.In, exp.Exists, exp.Any, exp.All)):
            found.append(node)
    return found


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


def _schema_path(node: exp.Table | exp.Column) -> str:
    """The catalog and schema a table or column is written with, as `s1` or `c.s1`."""
    return ".".join(part for part in (node.catalog, node.db) if part).lower()


def _projection_star(item: Expr) -> exp.Star | None:
    star = item.this if isinstance(item, exp.Column) else item
    return star if isinstance(star, exp.Star) else None


def _star_expansion(item: Expr, star: exp.Star, lowered: _Lowered) -> tuple[list[Expr], bool] | str:
    """The select items a star stands for, one per column in the input's
    order, and whether any is renamed; else why it stays one item.

    Each item is written as its column's qualified name and carries the
    column itself (`_Carried`), which its lowering binds: a derived table's
    repeat, which no name reaches, is carried on to the next relation so.
    Modifiers (DuckDB's) act on the star's own columns, each named by exactly
    one of them, never by a name an engine may have given a repeat."""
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

    def find(name: str, qualifier: str = "", schema: str = "") -> int | None:
        if _renamed(bindings, qualifier, schema, name) is not None:
            return None  # May be a name the engine gave a repeated column.
        found = [index for index, b in enumerate(bindings) if _named((b,), qualifier or b.qualifier, name, schema)]
        return found[0] if len(found) == 1 else None

    def star_column(column: Expr) -> int | None:
        return find(column.name.lower(), column.table.lower(), _schema_path(column)) if isinstance(column, exp.Column) else None

    excluded = {star_column(column) for column in star.args.get("except_") or ()}
    replaced = {find(alias.alias.lower()): alias for alias in star.args.get("replace") or ()}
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


class _Carried:
    """A star's column, in the meta of the item it expands to: SQLGlot's deep
    copy keeps it as itself, so the item binds that column, not a name."""

    def __init__(self, column: ir.OutputColumn):
        self.column = column

    def __deepcopy__(self, memo: object) -> _Carried:
        return self


def _named(bindings: Iterable[_Binding], qualifier: str, name: str, schema: str) -> list[_Binding]:
    """The bindings a column written `schema.qualifier.name` reads."""
    return [b for b in bindings if b.qualifier == qualifier and b.name == name and (not schema or b.schema == schema)]


def _renamed(bindings: Iterable[_Binding], qualifier: str, schema: str, name: str) -> tuple[str, str] | None:
    """The derived table's qualifier and the repeated name that `name` may
    be a rename of, when a column written `schema.qualifier.name` (no
    qualifier: of any source) is of the form `<repeated>_<digits>`, in a
    derived table that repeats the name: which column it reads is then the
    engine's (`ir/names.py`)."""
    for binding in bindings:
        if qualifier and (binding.qualifier != qualifier or (schema and binding.schema != schema)):
            continue
        base = next((base for base in sorted(binding.repeated) if may_be_renamed((base,), name)), None)
        if base is not None:
            return binding.qualifier, base
    return None


def _star_only(select: exp.Select) -> bool:
    return _only_star(select.expressions)


def _only_star(items: list[Expr]) -> bool:
    """Whether `items` is a lone `*` with no modifier: all the input's columns, as they are."""
    return len(items) == 1 and isinstance(items[0], exp.Star) and not any(items[0].args.values())


def _selected_output_names(select: exp.Select) -> tuple[str, ...]:
    return tuple(item.alias_or_name for item in select.expressions if not isinstance(item, exp.Star))


def _matching_output(group_expression: Expr, items: list[Expr]) -> Expr | None:
    return next(
        (item for item in items if (item.this if isinstance(item, exp.Alias) else item) == group_expression),
        None,
    )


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


def _unaliased(item: Expr) -> Expr:
    return item.this if isinstance(item, exp.Alias) else item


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


def _row_number_window(expression: Expr) -> exp.Window | None:
    """`expression` when it is a `row_number()` window call, however it is partitioned."""
    while isinstance(expression, exp.Paren):
        expression = expression.this
    return expression if isinstance(expression, exp.Window) and isinstance(expression.this, exp.RowNumber) else None


def _ended_set_operation(query: exp.Query, offset: int) -> exp.SetOperation | None:
    """The outermost set operation that `query`, ending at `offset`, is the
    last operand of (or the last operand of its last operand, ...) and that
    ends there too. Parentheses cannot end there: they are only passed
    through where INTERSECT, binding first, is regrouped in them."""
    found, node = None, query
    while isinstance(node.parent, exp.SetOperation | exp.Subquery):
        node = node.parent
        position = marker_position(node)
        if isinstance(node, exp.SetOperation) and position is not None and position[0] == offset:
            found = node
    return found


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


# Types whose equal values are identical: no collation (text has a comparison
# type only when compared by identity), no signed zero or NaN, no two
# spellings of one interval.
_IDENTITY_TYPES = {
    *exp.DataType.INTEGER_TYPES, *exp.DataType.TEXT_TYPES,
    exp.DataType.Type.DECIMAL, exp.DataType.Type.BOOLEAN, exp.DataType.Type.DATE, exp.DataType.Type.TIME,
    exp.DataType.Type.TIMESTAMP, exp.DataType.Type.UUID,
    # Timestamps without a zone, as each dialect spells them (DuckDB's TIMESTAMP is TIMESTAMPNTZ).
    exp.DataType.Type.TIMESTAMPNTZ, exp.DataType.Type.TIMESTAMP_S, exp.DataType.Type.TIMESTAMP_MS, exp.DataType.Type.TIMESTAMP_NS,
    exp.DataType.Type.DATETIME, exp.DataType.Type.DATETIME64,
}
# TIMESTAMPTZ is too, where it holds an instant only (`zoned_timestamp_is_instant`).

# Types whose values keep the zone they were given, where a TIMESTAMP WITH
# TIME ZONE is not an instant only: a CAST to another type reads that zone.
_ZONED_TYPES = {exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.TIMETZ}

# Types whose `null` (JSON's, a VARIANT's) is a non-null value that a CAST turns into NULL.
_JSON_TYPES = {exp.DataType.Type.JSON, exp.DataType.Type.JSONB, exp.DataType.Type.VARIANT, exp.DataType.Type.OBJECT}

# Composite types: a comparison of their values may be NULL for a NULL element.
_COMPOSITE_TYPES = {exp.DataType.Type.ARRAY, exp.DataType.Type.LIST, exp.DataType.Type.STRUCT, exp.DataType.Type.MAP, exp.DataType.Type.NESTED}

# The Builtins that compare two values, which compare composites element by element.
# Never NULL, in every dialect: a NULL operand is a value they compare.
_IS_DISTINCT_FROM = ir.Builtin(name="IS DISTINCT FROM", strict=(False, False), total=(False, False), injective=False)
# Never NULL: TRUE or FALSE, whatever its subquery returns.
_EXISTS = ir.Builtin(name="EXISTS", strict=(False,), total=(False,), injective=False)
_ORDER_COMPARISONS = {"<>", ">", ">=", "<", "<=", "BETWEEN"}
# Never NULL: `NULL IS TRUE` is FALSE, so never TRUE where the operand is NULL.
_IS_TRUE = ir.Builtin(name="IS TRUE", strict=(False,), total=(False,), injective=False, true_only_if_argument=True)
_IS_FALSE = ir.Builtin(name="IS FALSE", strict=(False,), total=(False,), injective=False, rejecting=(True,))


@cache
def _any_comparison(node: type[Expr]) -> ir.Builtin:
    """`x op ANY (...)`, in every dialect: FALSE over no values, even for a
    NULL `x`, else NULL where `x` is, so never TRUE where `x` is NULL. Not
    `ALL`, which is TRUE over no values."""
    names: dict[type[Expr], str] = {exp.EQ: "=", exp.NEQ: "<>", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<="}
    name = names[node]
    return ir.Builtin(name=f"{name} ANY", strict=(False, False), total=None, injective=False, rejecting=(True, False))

# Comparisons, whose operands a zoned timestamp's text may be.
_COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ, exp.NullSafeNEQ, exp.In, exp.Like, exp.ILike, exp.Between)

_EXACT_NUMERIC_TYPES = {*exp.DataType.INTEGER_TYPES, exp.DataType.Type.DECIMAL}

# The largest value of each signed integer type, the same in every dialect.
_INTEGER_MAXIMA = {
    exp.DataType.Type.TINYINT: 2**7 - 1, exp.DataType.Type.SMALLINT: 2**15 - 1,
    exp.DataType.Type.INT: 2**31 - 1, exp.DataType.Type.BIGINT: 2**63 - 1,
}


def _cast_integer_literal(expression: Expr) -> ir.LiteralValue | None:
    """The value of `CAST('1' AS INTEGER)` or `CAST(1 AS BIGINT)`: a
    non-negative integer, written as a number or a string with no sign,
    leading zero or space, within a signed integer type's range. That is the
    same integer in every dialect; a decimal (`CAST('1.5' AS INTEGER)` rounds
    or truncates by dialect) or any other cast is not folded."""
    if type(expression) is not exp.Cast:  # TRY_CAST and the like are not modelled
        return None
    to = expression.args.get("to")
    maximum = _INTEGER_MAXIMA.get(to.this) if isinstance(to, exp.DataType) else None
    value = literal_value(expression.this)
    if maximum is None or value is None or value.type == "boolean" or not _PLAIN_INTEGER.fullmatch(value.text):
        return None
    return ir.LiteralValue(type="numeric", text=value.text) if int(value.text) <= maximum else None


_PLAIN_INTEGER = re.compile(r"0|[1-9][0-9]{0,18}")

# Nodes whose value is not a function of the columns an expression reads.
# Builtins modelled only when the call sets no argument but their own.
_ONE_ARGUMENT_BUILTINS = (exp.Lower, exp.Upper, exp.Length, exp.Trim, exp.Abs, exp.Floor, exp.Ceil)

# Functions whose type follows their operands' (`rules/value_typing.py`), or that
# are not calls of a named function: no `unknown-function` warning.
_OPERAND_TYPED = (exp.Case, exp.If, exp.Nullif, exp.Coalesce, exp.Binary, exp.Unary, exp.Predicate, exp.Cast, exp.AggFunc, exp.Window)

_NOT_A_FUNCTION_OF_ITS_COLUMNS = (
    exp.Anonymous, exp.Rand, exp.Randn, exp.Uuid, exp.AggFunc, exp.Filter, exp.WithinGroup, exp.Window, exp.Query, exp.Subquery,
    exp.CurrentDate, exp.CurrentDatetime, exp.CurrentTime, exp.CurrentTimestamp, exp.Placeholder, exp.Parameter, exp.Star,
)


def _enum_type_values(definition: exp.ColumnDef, meaning: DialectSemantics) -> frozenset[ir.LiteralValue] | None:
    """The values of a column declared `ENUM('a', ...)`: its members, with
    their trailing spaces removed where the dialect does (MySQL)."""
    kind = definition.args.get("kind")
    if not (isinstance(kind, exp.DataType) and kind.this == exp.DataType.Type.ENUM and kind.expressions):
        return None
    values = [literal_value(member) for member in kind.expressions]
    if any(value is None or value.type != "string" for value in values):
        return None
    members = {value for value in values if value is not None}
    if meaning.enum_strips_trailing_spaces:
        members = {replace(value, text=value.text.rstrip(" ")) for value in members}
    return frozenset(members)


def _check_domains(condition: Expr, meaning: DialectSemantics) -> list[tuple[str, frozenset[ir.LiteralValue]]] | None:
    """The Enumerated Domains a CHECK condition states, by lower-cased
    column name, or None for a shape that states none sqlassert reads.

    A CHECK passes a row unless its condition is FALSE, so NULL passes. Each
    AND-ed `col IN (v, ...)` or `col = v` over non-null literals is FALSE for
    a non-null value equal to no v, which makes the whole condition FALSE: so
    every non-null value of col equals one of them, exactly what ENUM states.
    A NULL among the values would make the IN NULL instead, and pass any row.
    """
    parts = list(condition.flatten()) if isinstance(condition, exp.And) else [condition]
    found = []
    for part in parts:
        match part.unnest():
            case exp.EQ(this=exp.Column() as column, expression=value) | exp.EQ(this=value, expression=exp.Column() as column):
                values = [value]
            case exp.In(this=exp.Column() as column, expressions=list(values)) if values and part.unnest().args.get("query") is None:
                pass
            case _:
                return None
        literals = [literal_value(value) for value in values]
        if column.table or any(
            literal is None or (meaning.empty_string_is_null and literal.type == "string" and literal.text == "")
            for literal in literals
        ):
            return None
        found.append((column.name.lower(), frozenset(literal for literal in literals if literal is not None)))
    return found


def _engine(symbol: _Symbol) -> str | None:
    """The storage ENGINE a CREATE TABLE names (lower-cased), if any."""
    assert symbol.statement is not None
    engine = symbol.statement.find(exp.EngineProperty)
    return engine.name.lower() if engine is not None else None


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


def _is_positional(join: exp.Join) -> bool:
    return (join.args.get("method") or "").lower() == "positional"


def _join_kind(join: exp.Join, dialect: str) -> ir.JoinKind | None:
    """SEMI, ANTI and CROSS whatever the side; otherwise the side, else INNER
    (`STRAIGHT_JOIN`, and ASOF, which keeps a subset of the inner join's rows).
    None for a join whose semantics are not modelled: it lowers opaque."""
    if _is_positional(join):
        return "full"
    kind, side = (join.args.get("kind") or "").lower(), (join.args.get("side") or "").lower()
    if dialect == "clickhouse" and (side or kind not in {"", "inner", "cross"}):
        # TODO: check ClickHouse semantics. Outer joins pad with the column
        # type's default, not NULL, unless join_use_nulls is set; SEMI and ANTI
        # joins keep the right columns; ANY and ASOF pick one match.
        return None
    match kind, side:
        case ("semi" | "anti" | "cross") as kind, _:
            return kind
        case "" | "inner" | "outer" | "straight_join", ("left" | "right" | "full") as side:
            return side
        case "outer", "":
            return "full"
        case "" | "inner" | "straight_join", "":
            return "inner"
        case _:
            # TODO: check the semantics of each dialect's other join kinds
            # (ClickHouse ARRAY JOIN, ANY, ...) before modelling one.
            return None


def _join_label(join: exp.Join, dialect: str) -> str:
    keywords = " ".join(part for part in (join.side, join.kind, "JOIN") if part)
    source = join.this
    if _nested_join(source) is not None:
        return f"{keywords} ({', '.join(part.alias_or_name for part in _flattened([source]))})"
    if isinstance(source, exp.Subquery):
        return f"{keywords} subquery {source.alias}".rstrip()
    return f"{keywords} {source.sql(dialect=dialect)}"


def _select_label(select: exp.Query) -> str:
    node = select.parent
    while node is not None:
        match node:
            case exp.CTE():
                return f"CTE {node.alias}"
            case exp.Create():
                table = node.this.this if isinstance(node.this, exp.Schema) else node.this
                return f"view {table.name}"
            case exp.Subquery() if node.alias:
                return f"subquery {node.alias}"
            case exp.Subquery():
                return "subquery"
            case _:
                node = node.parent
    return "Root Select"
