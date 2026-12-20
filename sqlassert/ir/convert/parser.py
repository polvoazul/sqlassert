"""The driver: `IrParser` reads a parsed program's schema statements, discovers
its symbols, lowers its queries, and returns an `IrConversionResult`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace

from sqlglot import Expr, exp

from sqlassert import diagnostics as diag
from sqlassert import ir
from sqlassert.dialects import DialectSemantics, semantics
from sqlassert.diagnostics import Diagnostic
from sqlassert.properties import Property
from sqlassert.provenance import AttachmentSite, Origin, SQL
from sqlassert.sql_parse import ParsedProgram, written_sql
from sqlassert.ir.convert.shared import _Symbol, _MarkerReference, _ConstraintReference, _placed, _source_line, _USING_QUALIFIER
from sqlassert.ir.convert.aggregation import _Aggregation
from sqlassert.ir.convert.expressions import _Expressions
from sqlassert.ir.convert.joins import _Joins
from sqlassert.ir.convert.markers import _Markers
from sqlassert.ir.convert.queries import _Queries
from sqlassert.ir.convert.schema import _Schema
from sqlassert.ir.convert.scopes import _Scopes
from sqlassert.ir.convert.selects import _Selects
from sqlassert.ir.convert.sources import _Sources
from sqlassert.ir.convert.subqueries import _Subqueries
from sqlassert.ir.convert.value_types import _ValueTypes
from sqlassert.ir.convert.windows import _Windows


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


@dataclass
class IrParser(_Schema, _Scopes, _Queries, _Sources, _ValueTypes, _Joins, _Selects, _Subqueries, _Aggregation, _Windows, _Expressions, _Markers):
    dialect: str
    # Relations a caller binds Properties onto after conversion, by name as
    # SQL writes it, with the columns it names (the dbt plugin's relationships
    # tests): each is reached as a Foreign Key marker reaches its referenced
    # relation, so a table with no CREATE has those columns, and a fetcher
    # hydrates it.
    required_relations: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # The primary key of each table a catalog declares, by lower-case name: its
    # CREATE TABLE lists columns only, and the fetcher binds the key's
    # Properties, but a column-less REFERENCES and a GROUP BY read the key
    # here, as they read one declared in the SQL.
    catalog_primary_keys: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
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
    # `_declared_type` of each column it walked, with `through_sets`.
    _passed_types: dict[tuple[ir.OutputColumn, bool], exp.DataType | None] = field(default_factory=dict)
    # The comparisons already checked for a zoned timestamp's text, by id.
    _zone_checked: set[int] = field(default_factory=set)
    _untyped_calls: set[int] = field(default_factory=set)
    # Each composite column or CAST a comparison reads, by id, with the
    # comparison: a warning unless its elements are declared non-null.
    _composite_comparisons: dict[int, tuple[Origin, str, str, ir.ScalarExpr]] = field(default_factory=dict)
    _marker_targets: dict[int, _Symbol] = field(default_factory=dict)
    _marker_references: list[_MarkerReference] = field(default_factory=list)
    _constraint_references: list[_ConstraintReference] = field(default_factory=list)
    # The USING columns merged so far, for the qualifier of each one's binding.
    _using_columns: int = 0

    @property
    def semantics(self) -> DialectSemantics:
        return semantics(self.dialect)

    def parse(self, ast: ParsedProgram) -> IrConversionResult:
        for statement in (*ast.create_statements, ast.root_select):
            if statement is None:
                continue
            # One walk finds the first identifier and table sqlassert cannot
            # read, and every COLLATE; an identifier is reported first.
            identifier = dotted = None
            for node in statement.walk():
                match node:
                    case exp.Identifier() if (
                        identifier is None and self.dialect == "postgres" and node.quoted and node.name != node.name.lower()
                        and node.find_ancestor(exp.Collate, exp.CollateColumnConstraint) is None
                    ):
                        identifier = node
                    case exp.Collate() | exp.CollateColumnConstraint():
                        # Every COLLATE warns where it is written, whatever reads it.
                        written = node.find_ancestor(exp.ColumnDef) if isinstance(node, exp.CollateColumnConstraint) else node
                        self._warnings.append(Diagnostic(
                            diag.UNSUPPORTED_CONSTRUCT,
                            "COLLATE is not supported by sqlassert yet: only the dialect's default collation is, so facts that "
                            "compare its values are unknown",
                            self._origin(written or node, _source_line(written or node)),
                        ))
                    case exp.Table() if dotted is None and any("." in part.name for part in node.parts if isinstance(part, exp.Identifier)):
                        dotted = node
                    case _:
                        pass
            if identifier is not None:
                diagnostic = Diagnostic(diag.UNSUPPORTED_CONSTRUCT, "case-sensitive quoted PostgreSQL identifiers are not supported", self._origin(identifier))
                return IrConversionResult(ir.Program(), (), (diagnostic,))
            if dotted is not None:
                diagnostic = Diagnostic(diag.UNSUPPORTED_CONSTRUCT, "dots inside quoted relation identifiers are not supported", self._origin(dotted))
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
                relation=symbol.name,
            )
            for symbol in self._symbols
            if symbol.role is ir.RelationRole.TABLE and symbol.statement is None
        ]

    def _placed(self, node: Expr) -> Origin:
        """`node`'s Origin with where it is written, for a relation an
        explanation points at (`rules/causes`)."""
        return _placed(self._origin(node), node)

    def _written(self, node: Expr) -> Callable[[], str]:
        """What writes out `node`'s SQL, for an IR node's description: only a report reads one.

        Every renderer captures the dialect, never the parser: a kept report
        must not keep the parser's symbols and indexes alive."""
        dialect = self.dialect
        return lambda: node.sql(dialect=dialect)

    def _origin(self, node: Expr, line: int | None = None) -> Origin:
        # A star's expansion names a merged USING column by a qualifier no SQL can write (`_merge_using`).
        dialect = self.dialect
        return Origin(SQL, lambda: written_sql(node, dialect).replace(_USING_QUALIFIER, "using"), line)
