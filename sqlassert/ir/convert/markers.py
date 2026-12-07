"""Property Markers and Attachment Sites: column markers on a query, each
site's syntax, Foreign Key markers linked to their referenced relation, and
markers left unanalyzed."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, assert_never

from sqlglot import exp

from sqlassert import diagnostics as diag
from sqlassert import ir
from sqlassert.ir.names import named_columns
from sqlassert.diagnostics import Diagnostic, quoted_all
from sqlassert.properties import (
    EnumeratedDomain, ForeignKey, FunctionalDependency, NonNullColumn, NonNullColumns, NonNullElements, NonNullUniqueSet, ReferentialCoverage,
    UniqueSet,
)
from sqlassert.provenance import AttachmentSite, Origin, SQL
from sqlassert.sql_parse import (
    JOIN_MARKER_NOUNS, MARKER_NOUNS, ParsedProgram, assertion_span, column_markers, exhaustive_span, join_marker_kind, join_origin, marker_position,
)
from sqlassert.ir.convert.shared import _Symbol, _MarkerReference, _missing, _ended_set_operation, _select_label

if TYPE_CHECKING:
    from sqlassert.ir.convert.parser import IrParser


class _Markers:
    def _register_column_markers(self: IrParser, relation: ir.RelationExpr, select: exp.Query) -> None:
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

    def _add_attachment_site(self: IrParser, node: exp.Join | exp.Case, label: str, relation: ir.Join | ir.SimpleCase) -> None:
        """The site before a JOIN or simple CASE."""
        position = marker_position(node)
        if position is not None:
            offset, line = position
            site = AttachmentSite(label, line, offset, False)
            self._attachment_sites.append((site, relation))
            if isinstance(node, exp.Join):
                self._syntax[site] = node

    def _add_query_site(
        self: IrParser, query: exp.Select | exp.SetOperation, relation: ir.RelationExpr, written: exp.Select | None,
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

    def _link_marker_references(self: IrParser) -> None:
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

    def _columns_named(self: IrParser, relation: ir.RelationExpr, names: Iterable[str]) -> tuple[ir.OutputColumn, ...] | None:
        names = tuple(names)
        found, ambiguous, unknown = named_columns(relation.output_columns, names)  # As a marker names them.
        return None if ambiguous or unknown else tuple(found[name.lower()] for name in names)

    def _report_cycle(self: IrParser, symbol: _Symbol, table: exp.Table) -> None:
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

    def _report_unanalyzed(self: IrParser, ast: ParsedProgram) -> None:
        joins, cases, selects = _marked(ast)
        for join in joins:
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
        for case in cases:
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
        for select in selects:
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


def _marked(ast: ParsedProgram) -> tuple[list[exp.Join], list[exp.Case], list[exp.Query]]:
    """The joins, simple CASEs and Selects or set operations of `ast` that
    carry a marker, in one walk of each statement."""
    joins: list[exp.Join] = []
    cases: list[exp.Case] = []
    selects: list[exp.Query] = []
    for statement in (*ast.create_statements, ast.root_select):
        for node in statement.walk() if statement is not None else ():
            match node:
                case exp.Join() if assertion_span(node) is not None:
                    joins.append(node)
                case exp.Case() if exhaustive_span(node) is not None:
                    cases.append(node)
                case exp.Select() | exp.SetOperation() if column_markers(node):
                    selects.append(node)
                case _:
                    pass
    return joins, cases, selects
