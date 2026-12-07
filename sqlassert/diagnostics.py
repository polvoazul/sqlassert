"""Explicit statements about what analysis could not do.

A diagnostic reports a program the engine does not support. It is never a
Disproof and never an inference: it says that analysis stopped short, and why.

A warning is a Diagnostic too, reported apart (`Report.warnings`): the program
is supported, but a fact a connection would supply is missing, so analysis
treats it as unknown (ADR 0005). So are a catalog foreign key onto a
table the SQL declares that cannot be bound to that declaration, and, about
the SQL itself (`SQL_WARNINGS`), a constraint the dialect does not enforce,
a CHECK constraint that states no Enumerated Domain, a comparison that depends on something the
values do not show, like a zoned timestamp's zone (`dialects.py`), a
comparison of composites whose elements may be NULL, a proved Property
that holds only because a column it names is always NULL, a name that may
be one the engine gave a repeated column of a derived table, and a function
call whose result type sqlassert does not know for the dialect.
Warnings never make a Report fail.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlassert.provenance import Origin

def quoted(name: str) -> str:
    """A column name, or a term naming one, as messages write it: 'job'."""
    return f"'{name}'"


def quoted_all(names: Iterable[str]) -> str:
    return ", ".join(quoted(name) for name in names)


CATALOG_METADATA_UNAVAILABLE = "catalog-metadata-unavailable"
ALWAYS_NULL_COLUMN = "always-null-column"
AMBIGUOUS_COLUMN = "ambiguous-column"
AMBIGUOUS_DUPLICATE_COLUMN = "ambiguous-duplicate-column"
CARDINALITY_ON_FILTERING_JOIN = "cardinality-on-filtering-join"
CATALOG_RELATION_NOT_FOUND = "catalog-relation-not-found"
COMPOSITE_COMPARISON = "composite-comparison"
CONSTRAINT_WITHOUT_TABLE = "constraint-without-table"
DUPLICATE_DECLARATION = "duplicate-declaration"
IGNORED_CHECK_CONSTRAINT = "ignored-check-constraint"
INCOMPLETE_CATALOG_METADATA = "incomplete-catalog-metadata"
INVALID_FOREIGN_KEY_CONSTRAINT = "invalid-foreign-key-constraint"
MULTIPLE_ROOT_SELECTS = "multiple-root-selects"
RECURSIVE_VIEW_DEFINITION = "recursive-view-definition"
SEARCH_BUDGET_EXCEEDED = "search-budget-exceeded"
SQL_PARSE_FAILED = "sql-parse-failed"
UNANALYZED_ASSERTION = "unanalyzed-assertion"
UNATTACHED_MARKER = "unattached-marker"
UNBOUND_FOREIGN_KEY = "unbound-foreign-key"
UNDECLARED_TABLE = "undeclared-table"
UNKNOWN_ASSERTED_COLUMN = "unknown-asserted-column"
UNKNOWN_FUNCTION = "unknown-function"
UNRESOLVED_ASSERTED_COLUMN = "unresolved-asserted-column"
UNKNOWN_REFERENCED_COLUMN = "unknown-referenced-column"
UNRECOGNIZED_MARKER = "unrecognized-marker"
UNSUPPORTED_CONSTRUCT = "unsupported-construct"
UNSUPPORTED_CREATE_STATEMENT = "unsupported-create-statement"
UNSUPPORTED_NATURAL_JOIN = "unsupported-natural-join"
UNSUPPORTED_STATEMENT = "unsupported-statement"
ZONED_TIMESTAMP_CAST = "zoned-timestamp-cast"


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    origin: Origin | None = None
    # The relation it is about, by name, when it is about one: for a caller
    # that reports it with that relation rather than where it was found.
    relation: str | None = None


# Warnings about the SQL itself, which no connection answers: `analyze_database` keeps them.
SQL_WARNINGS = frozenset({
    ALWAYS_NULL_COLUMN, AMBIGUOUS_DUPLICATE_COLUMN, COMPOSITE_COMPARISON, IGNORED_CHECK_CONSTRAINT, UNKNOWN_FUNCTION,
    ZONED_TIMESTAMP_CAST,
})
